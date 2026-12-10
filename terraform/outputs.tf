output "cluster_name" {
  description = "클러스터 이름"
  value       = cloudstack_kubernetes_cluster.main.name
}

output "cluster_state" {
  description = "클러스터 상태 (Running 이면 정상)"
  value       = cloudstack_kubernetes_cluster.main.state
}

# 노드 IP 는 이 provider 로 읽을 수 없다(수업 코드 주석). 콘솔 > 컴퓨트 > 인스턴스에서 확인한다.
output "next_steps" {
  description = "다음 확인 절차"
  value       = <<-EOT
    1) 콘솔 > 컴퓨트 > 인스턴스에서 ${cloudstack_kubernetes_cluster.main.name}-control 로 시작하는 VM 의 IP 확인
    2) VPN 연결 후: ssh cloud@<컨트롤 노드 IP>
    3) kubectl get nodes -o wide, kubectl get storageclass
  EOT
}

output "vm_ips" {
  description = "클러스터 밖 VM 의 사설 IP (db-1, db-2, lb, k6, cache, 복원 시험 중에는 restore 도)"
  value = merge(
    { for k, v in cloudstack_instance.vm : k => v.ip_address },
    { for v in cloudstack_instance.restore : "restore" => v.ip_address },
  )
}
