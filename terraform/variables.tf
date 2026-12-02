variable "lab_name" {
  description = "ชื่อ lab (ใช้เป็น prefix ของทุก resource)"
  type        = string

  validation {
    condition     = can(regex("^[a-z0-9-]{1,32}$", var.lab_name))
    error_message = "lab_name ต้องเป็น a-z, 0-9, - เท่านั้น (ไม่เกิน 32 ตัวอักษร)"
  }
}

variable "region" {
  description = "AWS region ที่จะสร้าง lab"
  type        = string
  default     = "ap-southeast-1"
}

variable "os" {
  description = "OS ของ VM ใน lab นี้ (ดูรายชื่อที่รองรับใน locals.os_catalog)"
  type        = string
  default     = "amazon-linux-2023"
}

variable "instance_type" {
  description = "ขนาดของ VM ต่อ user"
  type        = string
  default     = "t3.small"
}

variable "users" {
  description = "รายชื่อ user/ลูกค้า (หนึ่งคนได้หนึ่ง VM)"
  type        = list(string)

  validation {
    condition     = alltrue([for u in var.users : can(regex("^[a-z0-9-]{1,30}$", u))])
    error_message = "ชื่อ user ต้องเป็น a-z, 0-9, - เท่านั้น"
  }
}

variable "allowed_cidr" {
  description = "CIDR ที่อนุญาตให้เข้าถึง VM (แนะนำให้จำกัดเป็น IP ของสถานที่อบรม)"
  type        = string
  default     = "0.0.0.0/0"
}

variable "extra_open_ports" {
  description = "พอร์ตเพิ่มเติมที่ต้องเปิดสำหรับ lab (เช่น 80, 8080)"
  type        = list(number)
  default     = []
}

variable "root_volume_gb" {
  description = "ขนาด disk ของ VM (GB)"
  type        = number
  default     = 30
}

variable "custom_ami" {
  description = "AMI ID ของตัวเอง (BYOL เช่น Windows 10/11 ที่ import มา) — ถ้าระบุจะไม่ใช้ os_catalog"
  type        = string
  default     = ""
}

variable "custom_username" {
  description = "username สำหรับเข้าเครื่องเมื่อใช้ custom_ami"
  type        = string
  default     = ""
}

variable "custom_is_windows" {
  description = "custom_ami เป็น Windows หรือไม่ (มีผลกับ RDP/SSH และการถอดรหัสผ่าน)"
  type        = bool
  default     = false
}

variable "user_data" {
  description = "สคริปต์ bootstrap ที่จะรันตอน VM บูตครั้งแรก (cloud-init / PowerShell)"
  type        = string
  default     = ""
}

variable "expire_date" {
  description = "วันหมดอายุของ lab (แสดงเป็น tag เพื่อช่วยตามลบ resource)"
  type        = string
  default     = ""
}

variable "use_spot" {
  description = "ใช้ spot instance (ถูกกว่า 60-70% แต่ AWS ยึดคืนได้ — เหมาะกับ lab ที่สร้างใหม่ได้เร็ว)"
  type        = bool
  default     = false
}

variable "user_os" {
  description = "OS ของเครื่องรายคน (user => os จาก os_catalog) — คนที่ไม่อยู่ใน map ใช้ var.os / custom_ami"
  type        = map(string)
  default     = {}

  validation {
    condition = alltrue([for os in values(var.user_os) : contains([
      "amazon-linux-2023", "amazon-linux-2", "ubuntu-20.04", "ubuntu-22.04", "ubuntu-24.04",
      "debian-11", "debian-12", "suse-15", "windows-2025", "windows-2022", "windows-2019", "windows-2016",
      "kali-linux",
    ], os)])
    error_message = "user_os มี OS ที่ไม่รองรับ"
  }
}

variable "user_disk_gb" {
  description = "ขนาด disk (GB) รายเครื่อง — คนที่ไม่อยู่ใน map ใช้ root_volume_gb (ลดขนาดไม่ได้ เพิ่มได้อย่างเดียว)"
  type        = map(number)
  default     = {}

  validation {
    condition     = alltrue([for v in values(var.user_disk_gb) : v >= 8 && v <= 2048])
    error_message = "user_disk_gb ต้องอยู่ระหว่าง 8-2048 GB"
  }
}

variable "user_instance_type" {
  description = "ขนาดเครื่องรายคน (user => instance type) — คนที่ไม่อยู่ใน map ใช้ instance_type ของ lab"
  type        = map(string)
  default     = {}

  validation {
    condition     = alltrue([for t in values(var.user_instance_type) : can(regex("^[a-z0-9-]+\\.[a-z0-9]+$", t))])
    error_message = "user_instance_type ต้องเป็นชื่อ instance type เช่น t3.xlarge"
  }
}
