# Solid Cloud(Apache CloudStack) provider.
# 출처: 수업 저장소 dku-infra-course/lab1 terraform/w11-k8s 를 바탕으로 과제 구성에 맞게 수정
terraform {
  required_version = ">= 1.5"
  required_providers {
    cloudstack = {
      source  = "cloudstack/cloudstack"
      version = "~> 0.5.0" # 수업과 같은 버전으로 고정 (재현성)
    }
  }
}

provider "cloudstack" {
  api_url    = var.api_url
  api_key    = var.api_key
  secret_key = var.secret_key
}
