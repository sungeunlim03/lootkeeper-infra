# ----- 접속 정보 (실제 값은 terraform.tfvars 에만, 저장소에 올리지 않음) -----
variable "api_url" {
  description = "CloudStack API 엔드포인트"
  type        = string
  default     = "https://dku.kloud.zone/client/api"
}

variable "api_key" {
  description = "CloudStack API Key (콘솔 우측 상단 프로필 > 사용자 상세 > API 키 생성)"
  type        = string
  sensitive   = true
}

variable "secret_key" {
  description = "CloudStack Secret Key"
  type        = string
  sensitive   = true
}

# ----- 공통 -----
variable "name_prefix" {
  description = "자원 이름 접미사(학번). 클러스터 이름은 lk-<name_prefix>"
  type        = string
}

variable "zone_name" {
  description = "존 이름"
  type        = string
  default     = "DKU"
}

variable "shared_network_id" {
  description = "Shared Network ID (콘솔 Networks 상세). 비우면 격리망이 생겨 클러스터 생성이 멈추므로 필수"
  type        = string

  validation {
    condition     = length(trimspace(var.shared_network_id)) > 0
    error_message = "shared_network_id 는 비울 수 없다. 콘솔 Networks 에서 Shared Network 의 ID 를 복사해 넣는다."
  }
}

variable "ssh_public_key_path" {
  description = "노드·VM 접속용 SSH 공개키 경로"
  type        = string
  default     = "~/.ssh/id_ed25519.pub"

  validation {
    condition     = fileexists(pathexpand(var.ssh_public_key_path))
    error_message = "공개키 파일이 없다. ssh-keygen -t ed25519 로 만든 뒤 경로를 확인한다."
  }
}

# ----- 쿠버네티스 클러스터 (설계 문서 10장) -----
variable "kubernetes_version_name" {
  description = "콘솔에 등록된 Kubernetes 버전 이름"
  type        = string
  default     = "Kubernetes_1.32.5_with_Calico"
}

variable "node_offering" {
  description = "노드 오퍼링. Medium = 2 vCPU / 4GiB"
  type        = string
  default     = "Medium"
}

variable "control_nodes_size" {
  description = "컨트롤 노드 수. 자원 한도 때문에 1 (잔존 SPOF로 설계 문서에 명시)"
  type        = number
  default     = 1
}

variable "worker_size" {
  description = "워커 노드 수. 1대가 꺼져도 남은 노드로 버티도록 3"
  type        = number
  default     = 3

  validation {
    condition     = var.worker_size >= 1 && var.worker_size <= 4
    error_message = "worker_size 는 1~4 (계정 한도 16 vCPU 안에서 DB·lb·k6 VM 자리를 남겨야 함)."
  }
}

variable "node_root_disk_gb" {
  description = "노드 루트 디스크(GB)"
  type        = number
  default     = 20
}

# ----- 클러스터 밖 VM -----
variable "vm_template_name" {
  description = "VM 템플릿 이름 (featured). Ubuntu 24.04 → PostgreSQL 16"
  type        = string
  default     = "Ubuntu_24.04"
}

variable "vm_root_disk_gb" {
  description = "VM 루트 디스크(GB). 수업 자료: 템플릿 크기(20GB)와 다르면 plan 이 매번 교체를 보여 준다"
  type        = number
  default     = 20
}

# ----- 백업·복원 시험용 임시 VM -----
variable "restore_test_vm" {
  description = "true 이면 백업 복원 시험용 임시 VM(Small 1대)을 만든다. 시험이 끝나면 false 로 되돌려 지운다 (vCPU 한도가 빠듯함)"
  type        = bool
  default     = false
}
