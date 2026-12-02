# 이미 있는 값을 이름으로 조회한다 (조회 전용). 출처: 수업 저장소 lab1 w9-modules/data.tf
data "cloudstack_zone" "dku" {
  filter {
    name  = "name"
    value = var.zone_name
  }
}

data "cloudstack_template" "ubuntu" {
  template_filter = "featured"

  # 정규식. 앵커가 없으면 Ubuntu_24.04_VSCode 같은 다른 템플릿이 걸릴 수 있다.
  filter {
    name  = "name"
    value = "^${var.vm_template_name}$"
  }
}

data "cloudstack_service_offering" "small" {
  filter {
    name  = "name"
    value = "Small"
  }
}

data "cloudstack_service_offering" "medium" {
  filter {
    name  = "name"
    value = "Medium"
  }
}
