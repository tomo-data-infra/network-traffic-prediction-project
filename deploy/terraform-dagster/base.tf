# deploy/terraform-dagster/base.tf
# Shared values, the Namespace, permissions, and the ConfigMap. The Secret stays outside Terraform (step 5).

locals {
  image_web = "dagster-web-daemon:dev"
  image_def = "dagster-definitions:dev"

  # dagster.yaml for Kubernetes, read from the kubectl manifest so there is only one copy
  dagster_yaml = yamldecode(file("${path.module}/../k8s-dagster/instance-configmap.yaml")).data["dagster.yaml"]

  # Same in all three Deployments: point the two addresses from the Secret at the Minikube host
  host_env = {
    DAGSTER_PG_HOST = "host.minikube.internal"
    DB_HOST         = "host.minikube.internal"
  }
}

resource "kubernetes_namespace_v1" "dagster" {
  metadata {
    name = "dagster"
  }
}

resource "kubernetes_service_account_v1" "dagster" {
  metadata {
    name      = "dagster"
    namespace = kubernetes_namespace_v1.dagster.metadata[0].name
  }
}

# Lets the web UI and daemon create, watch, and delete run Jobs in this namespace only
resource "kubernetes_role_v1" "run_launcher" {
  metadata {
    name      = "dagster-run-launcher"
    namespace = kubernetes_namespace_v1.dagster.metadata[0].name
  }
  rule {
    api_groups = ["batch"]
    resources  = ["jobs", "jobs/status"]
    verbs      = ["create", "delete", "get", "list", "watch"]
  }
  rule {
    api_groups = [""]
    resources  = ["pods", "pods/log", "pods/status"]
    verbs      = ["get", "list", "watch"]
  }
}

resource "kubernetes_role_binding_v1" "run_launcher" {
  metadata {
    name      = "dagster-run-launcher"
    namespace = kubernetes_namespace_v1.dagster.metadata[0].name
  }
  subject {
    kind      = "ServiceAccount"
    name      = kubernetes_service_account_v1.dagster.metadata[0].name
    namespace = kubernetes_namespace_v1.dagster.metadata[0].name
  }
  role_ref {
    api_group = "rbac.authorization.k8s.io"
    kind      = "Role"
    name      = kubernetes_role_v1.run_launcher.metadata[0].name
  }
}

resource "kubernetes_config_map_v1" "instance" {
  metadata {
    name      = "dagster-instance"
    namespace = kubernetes_namespace_v1.dagster.metadata[0].name
  }
  data = {
    "dagster.yaml" = local.dagster_yaml
  }
}
