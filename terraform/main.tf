# 1단계: 쿠버네티스 클러스터 (CKS)
# 다음 단계에서 DB VM 2대, lb VM, k6 VM 을 추가한다.

resource "cloudstack_ssh_keypair" "main" {
  name       = "lk-${var.name_prefix}"
  public_key = file(pathexpand(var.ssh_public_key_path))
}

resource "cloudstack_kubernetes_cluster" "main" {
  name               = "lk-${var.name_prefix}"
  description        = "LootKeeper cluster (control ${var.control_nodes_size} + worker ${var.worker_size})"
  zone               = var.zone_name
  kubernetes_version = var.kubernetes_version_name
  service_offering   = var.node_offering
  control_nodes_size = var.control_nodes_size
  size               = var.worker_size
  network_id         = var.shared_network_id # CKS는 Shared Network 에만 생성 가능
  noderootdisksize   = var.node_root_disk_gb
  keypair            = cloudstack_ssh_keypair.main.name
}
