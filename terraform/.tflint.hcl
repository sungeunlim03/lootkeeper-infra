# tflint 설정. terraform 규칙(바이너리에 내장)을 전부 켠다.
# CloudStack 전용 tflint 규칙 묶음은 없으므로 provider 고유 설정 검사는 trivy·리뷰로 보완한다.
config {
  call_module_type = "none"
}

plugin "terraform" {
  enabled = true
  preset  = "all"
}
