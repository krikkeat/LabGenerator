"""Job runner — รัน terraform เบื้องหลังทีละงาน (สร้าง/refresh/destroy lab)

ทำไม max_workers=1: terraform อนุญาต operation เดียวต่อ workspace อยู่แล้ว
และ deployment model คือ instructor คนเดียวบนเครื่องตัวเอง — คิวเดียวพอ

ทำไม TF_WORKSPACE แทน `terraform workspace select`: การ select เปลี่ยน
global state (.terraform/environment) ซึ่งจะชนกันถ้า API อ่าน output ของ
lab หนึ่งระหว่างที่ job กำลัง apply อีก lab หนึ่ง — ส่ง env var แยกต่อ
subprocess ปลอดภัยกว่า
"""

import contextlib
import io
import json
import os
import subprocess
import threading
import re
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import labctl
from . import aws, db

BASE_DIR = Path(__file__).resolve().parent.parent
TF_DIR = BASE_DIR / "terraform"
LOGS_DIR = BASE_DIR / "logs" / "jobs"

_executor = ThreadPoolExecutor(max_workers=1)
# กัน terraform สอง process แตะ backend/plugin dir พร้อมกันตอน init
_tf_init_lock = threading.Lock()

# ร่องรอยของ credential พังใน output ของ terraform — เอาไว้แปะคำแนะนำต่อท้าย
# ข้อความ error แทนที่จะโยน stack ดิบ ๆ ของ AWS SDK ใส่หน้าผู้ใช้
_CRED_MARKERS = ("ExpiredToken", "InvalidClientTokenId", "SignatureDoesNotMatch",
                 "UnrecognizedClientException", "AuthFailure",
                 "no EC2 IMDS role found", "failed to refresh cached credentials",
                 "no valid providers in chain", "NoCredentialProviders")


class JobFailure(Exception):
    pass


_OPTIN_RE = re.compile(r"OptInRequired.*?(https://aws\.amazon\.com/marketplace/pp\?sku=[A-Za-z0-9]+)")


def _optin_msg(url):
    return ("\n\nAMI นี้มาจาก AWS Marketplace และ account นี้ยังไม่ได้ Subscribe\n"
            f"→ เปิด {url} แล้วกด Continue to Subscribe → Accept Terms (ฟรี ทำครั้งเดียวต่อ account)\n"
            "→ รอสถานะ Active ประมาณ 1-2 นาที แล้วเพิ่มเครื่องนี้ใหม่")


def _cred_fail_msg():
    return "\n\ncredential ของ AWS หมดอายุหรือใช้ไม่ได้แล้ว\n" + aws.RELOGIN_HINT


def _cred_suffix(text):
    return _cred_fail_msg() if any(m in text for m in _CRED_MARKERS) else ""


_LOCAL_ONLY_COMMANDS = ("output", "workspace", "show", "state", "version")


def _tfrun(args, lab=None, log=None, capture=False):
    """รัน terraform; lab → ส่ง TF_WORKSPACE, log → stream ทีละบรรทัดลงไฟล์"""
    exe = labctl.terraform_bin()
    if exe is None:
        raise JobFailure(labctl.TF_MISSING_MSG)
    cmd = [exe, f"-chdir={TF_DIR}"] + args
    try:
        env = aws.terraform_env()      # ทางเดียวกับที่ CLI ใช้ — กติกาไม่แยกกันเพี้ยน
    except aws.AwsError as e:
        # output/workspace อ่านแค่ state ในเครื่อง ไม่ต้องคุยกับ AWS — SSO หมดอายุ
        # ต้องไม่ทำให้หน้า lab มองไม่เห็นเครื่องที่ยังรันอยู่
        if args and args[0] in _LOCAL_ONLY_COMMANDS:
            env = dict(os.environ)
        else:
            raise JobFailure(str(e)) from e
    env.pop("AWS_PROFILE", None)       # คีย์ที่ยัดตรง ๆ ต้องชนะโปรไฟล์อื่น
    # log ไปแสดงในหน้าเว็บ — escape สีของ terraform กลายเป็นขยะ [31m บนจอ
    env["TF_CLI_ARGS"] = "-no-color"
    if lab:
        env["TF_WORKSPACE"] = lab
    else:
        env.pop("TF_WORKSPACE", None)
    if log is not None:
        log.write(f"$ terraform {' '.join(args)}\n")
        log.flush()
        try:
            proc = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, text=True)
        except OSError as e:
            raise JobFailure(f"{labctl.TF_MISSING_MSG}\n(รายละเอียด: {e})") from e
        cred_err = False
        optin_url = None
        for line in proc.stdout:
            log.write(line)
            log.flush()
            if not cred_err and any(m in line for m in _CRED_MARKERS):
                cred_err = True
            if optin_url is None and (m := _OPTIN_RE.search(line)):
                optin_url = m.group(1)
        proc.wait()
        if proc.returncode != 0:
            msg = f"terraform {' '.join(args)} ล้มเหลว (exit {proc.returncode})"
            if optin_url:
                msg += _optin_msg(optin_url)
            elif cred_err:
                msg += _cred_fail_msg()
            raise JobFailure(msg)
        return None
    try:
        res = subprocess.run(cmd, env=env, capture_output=True, text=True)
    except OSError as e:
        raise JobFailure(f"{labctl.TF_MISSING_MSG}\n(รายละเอียด: {e})") from e
    if res.returncode != 0:
        raise JobFailure(f"terraform {' '.join(args)} ล้มเหลว:\n{res.stderr}"
                         + _cred_suffix(res.stderr + res.stdout))
    return res.stdout if capture else None


def _assert_state(lab):
    """destroy ที่ไม่มี state = terraform ลบอะไรไม่ได้เลย แต่จะจบด้วย exit 0
    แล้วเราจะไปตั้งสถานะเป็น destroyed ทั้งที่ resource ยังรัน (และยังคิดเงิน) อยู่บน AWS
    — ต้องดักไว้ ไม่ใช่ปล่อยให้ lab หายไปจากจอเงียบ ๆ"""
    import json
    p = labctl.TF_STATE_DIR / lab / "terraform.tfstate"
    n = None
    if p.exists() and p.stat().st_size:
        try:
            data = json.loads(p.read_text())
            n = sum(len(r.get("instances", [])) for r in data.get("resources", []))
        except (ValueError, OSError):
            n = None
    if n:
        return
    raise JobFailure(
        f"ไม่พบ state ของ '{lab}' ที่ {p} — terraform ลบอะไรไม่ได้\n"
        "ถ้า lab นี้เคยสร้างสำเร็จ แปลว่า resource ยังอยู่บน AWS แต่หลุดจากการติดตามแล้ว\n"
        "→ ไปลบเองใน AWS console โดยกรองด้วย tag LabName=" + lab
        + " (Resource Groups & Tag Editor) แล้วค่อยเคลียร์ lab นี้ออกจากจอ")


def _preflight_aws(log):
    """ยืนยัน credential กับ STS ก่อนเริ่มงาน แล้วจำไว้ยัดให้ terraform ทุก process

    ต้องทำเพราะคีย์ที่ล็อกอินผ่านหน้าเว็บอยู่ใน env ของ process เท่านั้น (restart
    backend แล้วหาย) และ provider ไม่ได้ระบุ profile ไว้ — ถ้าไม่ยัดให้ SDK จะไล่
    หา credential ไม่เจอแล้วไปจบที่ EC2 IMDS timeout"""
    try:
        creds = aws.resolve_verified()
    except aws.AwsError as e:
        raise JobFailure(str(e)) from e
    # ให้ labctl.tf() ที่รันในโปรเซสนี้ (ขั้น export) เห็นคีย์ชุดเดียวกัน
    # ส่วน subprocess terraform รับ env จาก aws.terraform_env() ใน _tfrun อีกที
    os.environ.update(aws.credential_env(creds))
    os.environ.pop("AWS_PROFILE", None)
    log.write(f"AWS: {creds['arn']}\n"
              f"     account {creds['account']} · {creds['region']} · {creds['method']}\n\n")
    log.flush()


def tf_outputs_for(lab):
    """เหมือน labctl.tf_outputs แต่ระบุ workspace ผ่าน env — ใช้จาก API request ได้
    โดยไม่ไปสลับ workspace ใต้เท้า job ที่กำลังรัน"""
    import json
    raw = _tfrun(["output", "-json"], lab=lab, capture=True)
    out = json.loads(raw)
    if "lab_info" not in out:
        return None
    return {k: v["value"] for k, v in out.items()}


def _ensure_init(log):
    with _tf_init_lock:
        if not (TF_DIR / ".terraform").exists():
            _tfrun(labctl.tf_init_args(), log=log)


def _ensure_workspace(lab, log):
    existing = _tfrun(["workspace", "list"], capture=True)
    names = [w.strip().lstrip("* ").strip() for w in existing.splitlines()]
    if lab not in names:
        _tfrun(["workspace", "new", lab], capture=True)
    log.write(f"workspace: {lab}\n")
    log.flush()


def _set_phase(job_id, phase):
    db.update_job(job_id, phase=phase)


def _export_lab(cfg, lab, log):
    """เรียก labctl.export_lab โดยชี้ TF_WORKSPACE ให้ tf() ภายในถูก workspace
    และเก็บข้อความ info() ลง log — job ถูก serialize อยู่แล้วจึงแตะ environ ได้

    คืนรายชื่อ user ที่รหัสผ่าน Windows ยังถอดไม่ได้"""
    os.environ["TF_WORKSPACE"] = lab
    try:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            pending = labctl.export_lab(cfg)
        log.write(buf.getvalue())
        log.flush()
        return pending or []
    finally:
        os.environ.pop("TF_WORKSPACE", None)


# ---------------------------------------------------------------------------
# เฝ้ารอรหัสผ่าน Windows
#
# AWS ปล่อยรหัสผ่าน Administrator หลัง VM บูตเสร็จ (~4-5 นาที) ซึ่งช้ากว่าที่
# terraform apply จบมาก handout รอบแรกของ Windows lab จึงมักไม่มีรหัสผ่าน
# เดิมต้องให้ผู้สอนมานั่งกด Refresh เอง — ตัวนี้เฝ้าให้แล้วสร้าง handout ใหม่
# ทันทีที่ถอดรหัสได้ครบ
# ---------------------------------------------------------------------------

PW_WATCH_INTERVAL = 30
PW_WATCH_MAX_MINUTES = 20

_pw_watching = set()
_pw_lock = threading.Lock()


def _decrypt_pending(lab, pending):
    """ลองถอดรหัสผ่านของ user ที่ยังค้าง — คืนรายชื่อที่ยังถอดไม่ได้"""
    outputs = tf_outputs_for(lab)
    if not outputs:
        return pending
    enc = outputs.get("windows_passwords_encrypted", {})
    key_dir = labctl.KEYS_DIR / lab
    still = []
    for user in pending:
        key_path = key_dir / f"{user}.pem"
        if not key_path.exists() or not labctl.decrypt_windows_password(enc.get(user), key_path):
            still.append(user)
    return still


def start_password_watcher(cfg, pending):
    """เฝ้ารหัสผ่านใน thread แยก — ไม่กิน worker ของคิว job

    ใช้ thread แทนการนอนรอในตัว job เพราะคิวมี worker เดียว ถ้าไป sleep ในนั้น
    lab อื่นที่ผู้สอนสั่งต่อจะค้างรอไปด้วย
    """
    lab = cfg["lab_name"]
    if not pending:
        return
    with _pw_lock:
        if lab in _pw_watching:
            return          # มีตัวเฝ้าอยู่แล้ว อย่าซ้อน
        _pw_watching.add(lab)
    threading.Thread(target=_pw_watch_loop, args=(cfg, list(pending)), daemon=True).start()


def _pw_watch_loop(cfg, pending):
    lab = cfg["lab_name"]
    deadline = time.time() + PW_WATCH_MAX_MINUTES * 60
    try:
        while time.time() < deadline:
            time.sleep(PW_WATCH_INTERVAL)
            row = db.get_lab(lab)
            if row and row["status"] not in ("active", "provisioning"):
                return      # ถูกลบไประหว่างรอ — เลิกเฝ้า
            try:
                pending = _decrypt_pending(lab, pending)
            except (JobFailure, ValueError, OSError):
                continue    # อ่าน output ไม่ได้ชั่วคราว — ลองใหม่รอบหน้า
            if not pending:
                enqueue("export", cfg)
                return
    finally:
        with _pw_lock:
            _pw_watching.discard(lab)


def _run_job(job_id, kind, cfg):
    lab = cfg["lab_name"]
    log_path = Path(db.get_job(job_id)["log_path"])
    log_path.parent.mkdir(parents=True, exist_ok=True)
    db.update_job(job_id, state="running", started_at=time.time())
    if kind == "retire_account":
        _retire_account(job_id, cfg, log_path)
        return
    # lab ผูกกับ account ที่สร้างมัน — ทุก terraform ใน job นี้ใช้ account นั้น
    with aws.using_profile(cfg.get("aws_profile")):
        _run_job_body(job_id, kind, cfg, lab, log_path)


def _run_job_body(job_id, kind, cfg, lab, log_path):
    try:
        with open(log_path, "w", encoding="utf-8") as log:
            # เช็ค credential ก่อนแตะอะไรทั้งนั้น — ล้มตั้งแต่ก่อนสร้าง workspace
            # ดีกว่าไปล้มตอน apply แล้วทิ้ง workspace เปล่าค้างไว้
            _preflight_aws(log)
            varfile = labctl.build_tfvars(cfg)
            if kind == "create":
                _set_phase(job_id, "init")
                _ensure_init(log)
                _set_phase(job_id, "workspace")
                _ensure_workspace(lab, log)
                _set_phase(job_id, "apply")
                db.set_lab_status(lab, "provisioning")
                _tfrun(["apply", "-auto-approve", "-input=false",
                        f"-var-file={varfile.name}"], lab=lab, log=log)
                _set_phase(job_id, "export")
                pending = _export_lab(cfg, lab, log)
                db.set_lab_status(lab, "active")
                if pending:
                    log.write(f"\n[job] เฝ้ารอรหัสผ่าน Windows ของ {', '.join(pending)} "
                              f"— จะสร้าง handout ใหม่ให้เองเมื่อถอดได้ "
                              f"(เช็คทุก {PW_WATCH_INTERVAL} วิ นานสุด {PW_WATCH_MAX_MINUTES} นาที)\n")
                    start_password_watcher(cfg, pending)
            elif kind == "reset":
                # -replace ทำให้ terraform สร้าง instance ตัวนั้นใหม่ตัวเดียว
                # เครื่องของผู้เรียนคนอื่นใน workspace เดียวกันไม่ถูกแตะ
                target = cfg["_reset_user"]
                _set_phase(job_id, "reset")
                log.write(f"สร้างเครื่องของ {target} ใหม่ (เครื่องคนอื่นไม่ถูกแตะ)\n")
                _tfrun(["apply", "-auto-approve", "-input=false",
                        f"-replace=aws_instance.lab[\"{target}\"]",
                        f"-var-file={varfile.name}"], lab=lab, log=log)
                _set_phase(job_id, "export")
                pending = _export_lab(cfg, lab, log)
                if pending:
                    start_password_watcher(cfg, pending)
            elif kind == "add_users":
                # users เป็น for_each — apply ด้วยรายชื่อใหม่จึงสร้างเฉพาะเครื่องที่เพิ่ม
                _set_phase(job_id, "apply")
                log.write(f"เพิ่มเครื่อง: {', '.join(cfg.get('_new_users', []))} "
                          f"(เครื่องเดิมไม่ถูกแตะ)\n")
                _tfrun(["apply", "-auto-approve", "-input=false",
                        f"-var-file={varfile.name}"], lab=lab, log=log)
                _set_phase(job_id, "export")
                pending = _export_lab(cfg, lab, log)
                if pending:
                    start_password_watcher(cfg, pending)
            elif kind == "resize_disk":
                target = cfg["_resize_user"]
                _set_phase(job_id, "apply")
                log.write(f"ขยาย disk ของ {target}: {cfg['_resize_from']} → {cfg['_resize_to']} GB "
                          "(in-place — เครื่องไม่ reboot ข้อมูลไม่หาย)\n")
                _tfrun(["apply", "-auto-approve", "-input=false",
                        f"-var-file={varfile.name}"], lab=lab, log=log)
                _set_phase(job_id, "extend")
                _extend_filesystem(lab, target, log)
            elif kind == "resize_vm":
                target = cfg["_resize_user"]
                _set_phase(job_id, "apply")
                log.write(f"เปลี่ยนขนาดเครื่อง {target}: {cfg['_resize_from']} → {cfg['_resize_to']} "
                          "(AWS จะ stop → เปลี่ยน type → start · ข้อมูลไม่หาย · IP เปลี่ยน)\n")
                _tfrun(["apply", "-auto-approve", "-input=false",
                        f"-var-file={varfile.name}"], lab=lab, log=log)
                # IP ใหม่หลัง start — ดึงจาก AWS ให้ state ตรงก่อนสร้าง handout
                _set_phase(job_id, "export")
                _tfrun(["apply", "-refresh-only", "-auto-approve", "-input=false",
                        f"-var-file={varfile.name}"], lab=lab, log=log)
                pending = _export_lab(cfg, lab, log)
                if pending:
                    start_password_watcher(cfg, pending)
            elif kind == "extend_fs":
                target = cfg["_resize_user"]
                _set_phase(job_id, "apply")
                log.write(f"ขยาย filesystem ของ {target} ให้เต็ม disk (และติด SSM role ถ้ายังไม่มี)\n")
                _tfrun(["apply", "-auto-approve", "-input=false",
                        f"-var-file={varfile.name}"], lab=lab, log=log)
                _set_phase(job_id, "extend")
                _extend_filesystem(lab, target, log)
            elif kind == "remove_user":
                target = cfg["_remove_user"]
                _set_phase(job_id, "destroy")
                log.write(f"ลบเครื่องของ {target} (เครื่องคนอื่นไม่ถูกแตะ)\n")
                _tfrun(["apply", "-auto-approve", "-input=false",
                        f"-var-file={varfile.name}"], lab=lab, log=log)
                _set_phase(job_id, "cleanup")
                _remove_user_files(lab, target, log)
                _set_phase(job_id, "export")
                _export_lab(cfg, lab, log)
            elif kind == "export":
                # สร้าง handout ใหม่จาก state เดิม — ไม่เรียก apply/refresh จึงไม่
                # แตะ resource บน AWS เลย ใช้ตอนเปลี่ยน lab guide หรือแก้ title
                _set_phase(job_id, "export")
                _export_lab(cfg, lab, log)
            elif kind == "refresh":
                _set_phase(job_id, "refresh")
                _tfrun(["apply", "-refresh-only", "-auto-approve", "-input=false",
                        f"-var-file={varfile.name}"], lab=lab, log=log)
                _set_phase(job_id, "export")
                pending = _export_lab(cfg, lab, log)
                if pending:
                    log.write(f"\n[job] ยังเฝ้ารอรหัสผ่านของ {', '.join(pending)} ต่อให้\n")
                    start_password_watcher(cfg, pending)
            elif kind == "destroy":
                _assert_state(lab)
                _set_phase(job_id, "destroy")
                db.set_lab_status(lab, "destroying")
                _tfrun(["destroy", "-auto-approve", "-input=false",
                        f"-var-file={varfile.name}"], lab=lab, log=log)
                _set_phase(job_id, "cleanup")
                _tfrun(["workspace", "select", "default"], capture=True)
                try:
                    _tfrun(["workspace", "delete", lab], capture=True)
                except JobFailure as e:
                    log.write(f"(ลบ workspace ไม่ได้ — ข้าม: {e})\n")
                import shutil
                for d in (labctl.KEYS_DIR / lab, labctl.HANDOUTS_DIR / lab):
                    if d.exists():
                        shutil.rmtree(d)
                (labctl.HANDOUTS_DIR / f"{lab}-all.zip").unlink(missing_ok=True)
                varfile.unlink(missing_ok=True)
                # guide ที่ผู้สอนอัปโหลดไว้ให้ lab นี้ — ลบเฉพาะเมื่อสั่งมาชัดเจน
                # เพราะเป็นเนื้อหาที่พิมพ์เอง ไม่ใช่ของที่ terraform สร้างขึ้นใหม่ได้
                guide = cfg.get("lab_guide", "")
                if cfg.get("_delete_guide") and labctl.is_custom_guide(guide):
                    labctl.delete_custom_guide(guide)
                    log.write(f"ลบ lab guide: {guide}\n")
                db.set_lab_status(lab, "destroyed")
            log.write("\n[job] เสร็จสิ้น ✔\n")
        db.update_job(job_id, state="success", phase="done", finished_at=time.time())
    except BaseException as e:  # รวม SystemExit จาก die() ภายใน labctl
        msg = str(e) or e.__class__.__name__
        if kind == "add_users":
            msg += _rollback_new_users(lab, cfg.get("_new_users", []))
        elif kind == "resize_vm":
            msg += _rollback_size(lab, cfg["_resize_user"], cfg["_resize_from"])
        elif kind == "resize_disk":
            msg += _rollback_disk(lab, cfg["_resize_user"], cfg["_resize_from"],
                                  Path(log_path).read_text(encoding="utf-8", errors="ignore"))
        db.update_job(job_id, state="error", error=msg, finished_at=time.time())
        # refresh/export ไม่ได้แก้อะไรบน AWS — ล้มแล้ว lab ยังใช้งานได้ตามเดิม
        # อย่าไปปั๊ม error ทับสถานะที่ยังดีอยู่
        # add_users ล้มก็ไม่กระทบเครื่องเดิม — lab ยังใช้ต่อได้
        if kind not in ("refresh", "export", "add_users", "remove_user", "resize_disk", "extend_fs", "resize_vm"):
            db.set_lab_status(lab, "error")
        with open(log_path, "a", encoding="utf-8") as log:
            log.write(f"\n[job] ล้มเหลว: {msg}\n")


def _remove_user_files(lab, user, log):
    """ลบ key + handout ของผู้เรียนที่ถูกเอาออก — เครื่องไม่อยู่แล้ว ไฟล์ก็ชี้ไปที่ IP ที่ไม่มีอยู่"""
    import shutil
    targets = [labctl.KEYS_DIR / lab / f"{user}.pem",
               labctl.HANDOUTS_DIR / lab / user,
               labctl.HANDOUTS_DIR / lab / f"{lab}-{user}.zip"]
    for t in targets:
        if t.is_dir():
            shutil.rmtree(t)
        elif t.exists():
            t.unlink()
        else:
            continue
        log.write(f"ลบ {t.relative_to(labctl.BASE_DIR) if t.is_relative_to(labctl.BASE_DIR) else t}\n")
    (labctl.HANDOUTS_DIR / f"{lab}-all.zip").unlink(missing_ok=True)


GROW_LINUX_FS = r"""set -e
SRC=$(findmnt -no SOURCE /); PART=$(basename "$SRC")
DISK=$(lsblk -no pkname "$SRC"); NUM=$(cat /sys/class/block/$PART/partition)
sudo growpart "/dev/$DISK" "$NUM" || true          # NOCHANGE = ขยายไปแล้ว ไม่ใช่ error
if [ "$(findmnt -no FSTYPE /)" = xfs ]; then sudo xfs_growfs /; else sudo resize2fs "$SRC"; fi
df -h / | tail -1"""
GROW_WINDOWS_PS = ("Resize-Partition -DriveLetter C -Size "
                   "(Get-PartitionSupportedSize -DriveLetter C).SizeMax")
# Update-HostStorageCache: ให้ Windows เห็นขนาด disk ใหม่ก่อน — ไม่งั้น SizeMax ยังเป็นขนาดเดิม
GROW_WINDOWS_SSM = r"""Update-HostStorageCache
$max = (Get-PartitionSupportedSize -DriveLetter C).SizeMax
$cur = (Get-Partition -DriveLetter C).Size
if ($max -gt ($cur + 1MB)) { Resize-Partition -DriveLetter C -Size $max }
'C: {0:N1} GB, free {1:N1} GB' -f ((Get-Partition -DriveLetter C).Size/1GB), ((Get-PSDrive C).Free/1GB)"""
SSH_TIMEOUT = 60
# รอไม่นาน: เครื่องที่ได้ role ตอนสร้างจะ Online ภายในไม่กี่นาที ส่วนเครื่องเก่าที่เพิ่งติด role
# อาจใช้เวลาเป็นสิบนาที — ไม่คุ้มให้ผู้ใช้นั่งรอ บอกคำสั่งให้รันเองแทน
SSM_ONLINE_TIMEOUT = 3 * 60
SSM_POLL = 15


def _aws_cli_json(args, env, timeout=60):
    from . import accounts, tlstrust
    res = subprocess.run([accounts._aws_cli(), *args, "--output", "json"],
                         capture_output=True, text=True, timeout=timeout, env=tlstrust.cli_env(env))
    if res.returncode != 0:
        raise JobFailure((res.stderr or res.stdout).strip()[-300:])
    return json.loads(res.stdout or "{}")


def _ssm_powershell(instance_id, script, log):
    """รัน PowerShell ในเครื่องผ่าน SSM Run Command — คืน stdout หรือ raise JobFailure"""
    env = aws.terraform_env()
    env.pop("AWS_PROFILE", None)
    deadline = time.time() + SSM_ONLINE_TIMEOUT
    log.write("รอเครื่องลงทะเบียนกับ SSM")
    log.flush()
    while True:
        info = _aws_cli_json(["ssm", "describe-instance-information", "--filters",
                              f"Key=InstanceIds,Values={instance_id}"], env)
        items = info.get("InstanceInformationList", [])
        if items and items[0].get("PingStatus") == "Online":
            log.write(" — พร้อม\n")
            break
        if time.time() > deadline:
            raise JobFailure("เครื่องยังไม่พร้อมรับคำสั่งจาก SSM")
        log.write(".")
        log.flush()
        time.sleep(SSM_POLL)
    params = json.dumps({"commands": script.splitlines()})
    cmd = _aws_cli_json(["ssm", "send-command", "--instance-ids", instance_id,
                         "--document-name", "AWS-RunPowerShellScript",
                         "--parameters", params, "--comment", "labctl extend C:"], env)
    command_id = cmd["Command"]["CommandId"]
    for _ in range(40):
        time.sleep(SSM_POLL)
        try:
            inv = _aws_cli_json(["ssm", "get-command-invocation", "--command-id", command_id,
                                 "--instance-id", instance_id], env)
        except JobFailure:
            continue          # invocation ยังไม่ถูกสร้าง
        status = inv.get("Status")
        if status == "Success":
            return inv.get("StandardOutputContent", "").strip()
        if status in ("Failed", "Cancelled", "TimedOut"):
            raise JobFailure(inv.get("StandardErrorContent", "").strip()[-300:] or status)
    raise JobFailure("คำสั่ง SSM ไม่เสร็จภายในเวลา")


def _extend_filesystem(lab, user, log):
    """EBS ใหญ่ขึ้นแล้ว แต่ partition/filesystem ในเครื่องยังขนาดเดิม — ขยายให้ (Linux ผ่าน SSH)

    ไม่ทำให้ job ล้มถ้าขยายไม่ได้: disk บน AWS ขยายสำเร็จแล้ว ที่เหลือทำเองในเครื่องได้"""
    vm = ((tf_outputs_for(lab) or {}).get("lab_info") or {}).get(user)
    if not vm:
        log.write("อ่านข้อมูลเครื่องไม่ได้ — ข้ามการขยาย filesystem\n")
        return
    if vm["is_windows"]:
        try:
            out = _ssm_powershell(vm["instance_id"], GROW_WINDOWS_SSM, log)
            log.write(f"ขยาย drive C: แล้ว: {out.splitlines()[-1] if out else 'เสร็จ'}\n")
        except (JobFailure, OSError, subprocess.SubprocessError, ValueError) as e:
            log.write(f"ขยาย drive C: อัตโนมัติไม่สำเร็จ ({e})\n"
                      "→ เข้าเครื่องแล้วเปิด PowerShell (Run as Administrator) รัน\n"
                      f"  {GROW_WINDOWS_PS}\n(หรือ Disk Management → คลิกขวา C: → Extend Volume)\n")
        return
    key = labctl.KEYS_DIR / lab / f"{user}.pem"
    cmd = ["ssh", "-i", str(key), "-o", "BatchMode=yes", "-o", "ConnectTimeout=15",
           "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
           f"{vm['username']}@{vm['public_ip']}", GROW_LINUX_FS]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=SSH_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as e:
        res = None
        err = str(e)
    if res is not None and res.returncode == 0:
        log.write(f"ขยาย filesystem แล้ว: {res.stdout.strip().splitlines()[-1]}\n")
        return
    err = (res.stderr or res.stdout).strip()[-300:] if res is not None else err
    log.write("ขยาย filesystem อัตโนมัติไม่สำเร็จ (เช่น allowed_cidr ไม่รวม IP เครื่องนี้) — "
              f"SSH เข้าเครื่องแล้วรันเอง:\n{GROW_LINUX_FS}\n(รายละเอียด: {err})\n")


def _rollback_size(lab, user, previous):
    """เปลี่ยนขนาดไม่สำเร็จ (เช่น type นี้ไม่มีใน AZ): คืนค่าเดิมใน config"""
    import json as _json
    row = db.get_lab(lab)
    if not row or not row.get("config_json"):
        return ""
    stored = _json.loads(row["config_json"])
    sizes = dict(stored.get("user_instance_type") or {})
    if previous and previous != stored.get("instance_type"):
        sizes[user] = previous
    else:
        sizes.pop(user, None)
    stored["user_instance_type"] = sizes
    db.update_lab_config(lab, stored)
    return (f"\n\nคืนขนาดของ {user} เป็น {previous} ใน config แล้ว — ถ้าเครื่องค้างที่สถานะ stopped "
            "กด 'เปิดเครื่อง' บนบัตรได้เลย")


def _rollback_disk(lab, user, previous, msg):
    """ขยายไม่สำเร็จ: คืนขนาดเดิมใน config — ไม่งั้น apply ครั้งหน้าจะพยายามขยายซ้ำเอง"""
    import json as _json
    row = db.get_lab(lab)
    if not row or not row.get("config_json"):
        return ""
    stored = _json.loads(row["config_json"])
    disks = dict(stored.get("user_disk_gb") or {})
    disks[user] = previous
    stored["user_disk_gb"] = disks
    db.update_lab_config(lab, stored)
    hint = ("\n\nAWS ให้แก้ขนาด EBS ได้ครั้งเดียวต่อ 6 ชั่วโมงต่อ volume — รอแล้วลองใหม่"
            if "IncorrectModificationState" in msg or "6 hours" in msg else "")
    return f"{hint}\n\nคืนขนาด disk ของ {user} เป็น {previous} GB ใน config แล้ว"


def _rollback_new_users(lab, new_users):
    """เพิ่มเครื่องไม่สำเร็จ: เอาชื่อที่ไม่ได้เครื่องจริงออกจาก config

    config ถูกบันทึกก่อน apply (กัน apply ครั้งหน้าลบเครื่องที่สร้างไปแล้ว) — แต่ถ้าปล่อยชื่อที่
    สร้างไม่สำเร็จค้างไว้ จะเพิ่มใหม่ไม่ได้เพราะ "ชื่อซ้ำ" ส่วน key pair/กฎ SG ที่ apply ทิ้งไว้
    จะถูกเก็บกวาดเองใน apply ครั้งถัดไป"""
    import json as _json
    try:
        outputs = tf_outputs_for(lab) or {}
    except (JobFailure, ValueError, OSError):
        return ""          # อ่านไม่ได้ว่าเครื่องไหนเกิดแล้ว — ไม่เดา ปล่อย config ไว้
    made = set((outputs.get("lab_info") or {}).keys())
    drop = [u for u in new_users if u not in made]
    row = db.get_lab(lab)
    if not drop or not row or not row.get("config_json"):
        return ""
    stored = _json.loads(row["config_json"])
    stored["users"] = [u for u in stored.get("users", []) if u not in drop]
    user_os = {u: o for u, o in (stored.get("user_os") or {}).items() if u not in drop}
    if user_os:
        stored["user_os"] = user_os
    else:
        stored.pop("user_os", None)
    db.update_lab_config(lab, stored)
    return f"\n\nเอา {', '.join(drop)} ออกจากรายชื่อแล้ว — แก้สาเหตุแล้วกดเพิ่มเครื่องใหม่ได้เลย"


def find_config_for(lab_name):
    """หา config ของ lab: DB ก่อน (สร้างจาก UI) แล้วค่อย scan configs/*.json (สร้างจาก CLI)"""
    import json
    row = db.get_lab(lab_name)
    if row and row.get("config_json"):
        return json.loads(row["config_json"])
    configs_dir = BASE_DIR / "configs"
    if configs_dir.exists():
        for p in sorted(configs_dir.glob("*.json")):
            try:
                cfg = json.loads(p.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                continue
            if cfg.get("lab_name") == lab_name:
                return cfg
    return None


# ---------------------------------------------------------------------------
# auto-expire — lab ที่ถึงเวลา expires_at ถูกลบเองแม้ผู้สอนลืม
# (ทำงานเฉพาะตอน server เปิดอยู่ — ถ้าปิดอยู่ตอนครบเวลา จะลบทันทีที่เปิดครั้งถัดไป)
# ---------------------------------------------------------------------------

_scheduler_started = False


def start_scheduler():
    global _scheduler_started
    if _scheduler_started:
        return
    _scheduler_started = True
    threading.Thread(target=_expiry_loop, daemon=True).start()


# lab ที่เตือนไปแล้ว — เก็บคู่กับ expires_at เพื่อให้ต่อเวลาแล้วเตือนใหม่ได้
_warned = {}
_warn_lock = threading.Lock()


def clear_expiry_warning(lab_name):
    with _warn_lock:
        _warned.pop(lab_name, None)


def _warn_soon_to_expire(labs, now):
    """เตือนก่อน lab ถูกลบอัตโนมัติ — ผู้เรียนกำลังทำ lab อยู่แล้วเครื่องหายพร้อมกัน
    หมดคือเรื่องใหญ่ ผู้สอนต้องมีจังหวะกดต่อเวลาทัน"""
    for lab in labs:
        exp = lab.get("expires_at")
        if lab.get("status") != "active" or not exp:
            continue
        mins = (exp - now) / 60
        if not (0 < mins <= labctl.EXPIRY_WARN_MINUTES):
            continue
        name = lab["lab_name"]
        with _warn_lock:
            if _warned.get(name) == exp:
                continue
            _warned[name] = exp
        labctl.notify(f"labctl: {name} จะถูกลบใน {mins:.0f} นาที",
                      "กด 'ต่อเวลา' ในหน้า lab ถ้าคลาสยังไม่จบ")


def _expiry_loop():
    while True:
        try:
            now = time.time()
            all_labs = db.list_labs()
            _warn_soon_to_expire(all_labs, now)
            for lab in labctl.due_labs(all_labs, now):
                last = db.latest_job_for_lab(lab["lab_name"])
                if not labctl.should_attempt_destroy(last, now):
                    continue  # กำลังลบอยู่ หรือเพิ่งล้มไป — รอ cooldown ก่อน
                cfg = find_config_for(lab["lab_name"])
                if not cfg:
                    continue
                try:
                    cfg = labctl.apply_product(labctl.validate_config(dict(cfg)))
                except labctl.ConfigError:
                    continue
                enqueue("destroy", cfg)
        except Exception:
            pass  # scheduler ต้องไม่ตายเพราะ error ชั่วคราว
        time.sleep(60)


def enqueue(kind, cfg):
    job_id = uuid.uuid4().hex[:12]
    log_path = LOGS_DIR / f"{job_id}.log"
    db.create_job(job_id, cfg["lab_name"], kind, log_path)
    _executor.submit(_run_job, job_id, kind, cfg)
    return job_id


def sse_events(job_id):
    """generator สำหรับ Server-Sent Events: log ใหม่ทีละบรรทัด + phase + สถานะจบ"""
    import json as _json
    job = db.get_job(job_id)
    if not job:
        yield "event: error\ndata: ไม่พบ job\n\n"
        return
    log_path = Path(job["log_path"])
    offset = 0
    last_phase = None
    while True:
        job = db.get_job(job_id)
        if job["phase"] != last_phase and job["phase"]:
            last_phase = job["phase"]
            yield f"event: phase\ndata: {_json.dumps({'phase': last_phase, 'state': job['state']})}\n\n"
        if log_path.exists():
            with open(log_path, "r", encoding="utf-8", errors="replace") as f:
                f.seek(offset)
                chunk = f.read()
                offset = f.tell()
            for line in chunk.splitlines():
                yield f"event: log\ndata: {_json.dumps(line)}\n\n"
        if job["state"] in ("success", "error"):
            yield f"event: done\ndata: {_json.dumps({'state': job['state'], 'error': job['error']})}\n\n"
            return
        time.sleep(0.7)


def _retire_account(job_id, cfg, log_path):
    """ขั้นสุดท้ายของการลบ account: รันหลัง destroy ทุกตัว (คิว serial) — ถ้ายังมี lab
    ค้างอยู่ใน account นี้ ห้ามลบโปรไฟล์ เพราะจะไม่เหลือทางลบ lab นั้นอีก"""
    import json as _json
    from . import accounts
    profile = cfg["_profile"]
    try:
        with open(log_path, "w", encoding="utf-8") as log:
            left = [r["lab_name"] for r in db.list_labs()
                    if r["status"] != "destroyed"
                    and _json.loads(r.get("config_json") or "{}").get("aws_profile") == profile]
            if left:
                raise JobFailure(f"ยังมี lab ใน {profile} ที่ลบไม่สำเร็จ: {', '.join(left)} — "
                                 "ไม่ลบ account เพื่อให้ยังกลับไปลบ lab เหล่านั้นได้")
            session = accounts.profile_session(profile)
            if cfg.get("_sign_out") and session:
                others = [p["name"] for p in accounts.list_profiles()
                          if p["name"] != profile and accounts.profile_session(p["name"]) == session]
                if others:
                    log.write(f"ไม่ sign out SSO {session} — ยังมี account อื่นใช้อยู่: {', '.join(others)}\n")
                else:
                    revoked = accounts.sso_logout(session)
                    log.write(f"sign out SSO {session}: "
                              f"{'เพิกถอน token กับ AWS แล้ว' if revoked else 'token หมดอายุอยู่แล้ว — ลบ cache'}\n")
            accounts.remove_profile(profile)
            log.write(f"ลบโปรไฟล์ {profile} ออกจาก ~/.aws แล้ว (สำรองไว้ที่ ~/.aws/*.labctl-bak)\n")
            aws.reset_caches()
            log.write("\n[job] เสร็จสิ้น ✔\n")
        db.update_job(job_id, state="success", phase="done", finished_at=time.time())
    except BaseException as e:
        msg = str(e) or e.__class__.__name__
        db.update_job(job_id, state="error", error=msg, finished_at=time.time())
        with open(log_path, "a", encoding="utf-8") as log:
            log.write(f"\n[job] ล้มเหลว: {msg}\n")
