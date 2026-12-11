# 2단계: 클러스터 밖 VM (설계 문서 3장·10장)
#   db-1, db-2 : PostgreSQL (Medium). 복제 설정은 config/ 의 스크립트로 한다
#   lb         : Nginx (Small). 워커 NodePort 로 분산
#   k6         : 모의 결제사·부하 발생기 (Small)
#   cache      : 상태 조회 캐시 Redis (Small, 12/10 추가). 설정은 config/cache/setup-redis.sh (TLS·ACL·ufw)
#                캐시는 원본이 아니라서 디스크 저장을 끄고 1대만 둔다 → 죽어도 status-api 가 DB 로 조회 (가용성 영향 없음)
# Terraform 은 VM 생성까지만 맡고, 서버 안 설정은 스크립트로 한다(프로비저닝과 구성 관리 분리).

locals {
  ssh_public_key = trimspace(file(pathexpand(var.ssh_public_key_path)))

  vms = {
    "db-1"  = { offering = data.cloudstack_service_offering.medium.id, packages = ["postgresql", "postgresql-contrib", "ufw"] }
    "db-2"  = { offering = data.cloudstack_service_offering.medium.id, packages = ["postgresql", "postgresql-contrib", "ufw"] }
    "lb"    = { offering = data.cloudstack_service_offering.small.id, packages = ["nginx", "ufw"] }
    "k6"    = { offering = data.cloudstack_service_offering.small.id, packages = ["python3-venv", "ufw"] }
    "cache" = { offering = data.cloudstack_service_offering.small.id, packages = ["redis-server", "ufw"] }
  }
}

resource "cloudstack_instance" "vm" {
  for_each = local.vms

  # 클러스터를 먼저 만든 뒤에 VM 을 만든다. 12/12 destroy→apply 재현 때 둘을 동시에 만들자 컨트롤 VM 배치가 실패했고,
  # 실패 이벤트에 적힌 컨트롤 노드 주소를 lb VM 이 받아 쓰고 있었다 → 주소 경합 가능성(관리 서버 로그 미확인). 12/3 첫 구축은 클러스터가 먼저였다
  depends_on = [cloudstack_kubernetes_cluster.main]

  name             = "lk-${var.name_prefix}-${each.key}"
  display_name     = "lk-${var.name_prefix}-${each.key}"
  service_offering = each.value.offering
  network_id       = var.shared_network_id
  template         = data.cloudstack_template.ubuntu.id
  zone             = data.cloudstack_zone.dku.name
  root_disk_size   = var.vm_root_disk_gb
  keypair          = cloudstack_ssh_keypair.main.name
  expunge          = true # 삭제 시 볼륨까지 지워 한도를 돌려받는다

  user_data = templatefile("${path.module}/templates/vm-cloud-init.tftpl", {
    role           = each.key
    packages       = each.value.packages
    ssh_public_key = local.ssh_public_key
  })
}

# 백업 복원 시험용 임시 VM: restore_test_vm = true 일 때만 존재한다 (Small, 같은 템플릿).
# 시험이 끝나면 false 로 되돌려 지운다. 운영 VM(db-1, db-2)과 이름·역할 파일이 달라
# 복원 스크립트가 역할 파일(restore)로 대상을 확인할 수 있다.
resource "cloudstack_instance" "restore" {
  count = var.restore_test_vm ? 1 : 0

  name             = "lk-${var.name_prefix}-restore"
  display_name     = "lk-${var.name_prefix}-restore"
  service_offering = data.cloudstack_service_offering.small.id
  network_id       = var.shared_network_id
  template         = data.cloudstack_template.ubuntu.id
  zone             = data.cloudstack_zone.dku.name
  root_disk_size   = var.vm_root_disk_gb
  keypair          = cloudstack_ssh_keypair.main.name
  expunge          = true # 삭제 시 볼륨까지 지워 한도를 돌려받는다

  user_data = templatefile("${path.module}/templates/vm-cloud-init.tftpl", {
    role           = "restore"
    packages       = ["postgresql", "postgresql-contrib"]
    ssh_public_key = local.ssh_public_key
  })
}
