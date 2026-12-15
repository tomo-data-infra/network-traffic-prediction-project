# deploy/terraform-dagster/versions.tf
# Terraform and the Kubernetes provider. The provider talks to the cluster in ~/.kube/config.
terraform {
  required_version = ">= 1.5"
  required_providers {
    kubernetes = {
      source  = "hashicorp/kubernetes"
      version = "~> 2.0"
    }
  }
}

provider "kubernetes" {
  config_path    = "~/.kube/config"
  config_context = "minikube" # Never touch another cluster by mistake
}
