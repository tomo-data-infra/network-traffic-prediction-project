# deploy/terraform-dagster/definitions.tf
# Code location (gRPC server, port 4000). The Service name matches host: in workspace.yaml.
resource "kubernetes_deployment_v1" "definitions" {
  metadata {
    name      = "dagster-definitions"
    namespace = kubernetes_namespace_v1.dagster.metadata[0].name
  }
  spec {
    replicas = 1
    selector {
      match_labels = { app = "dagster-definitions" }
    }
    template {
      metadata {
        labels = { app = "dagster-definitions" }
      }
      spec {
        container {
          name              = "dagster-definitions"
          image             = local.image_def
          image_pull_policy = "Never"
          port {
            container_port = 4000
          }
          env_from {
            secret_ref {
              name = "dagster-env"
            }
          }
          dynamic "env" {
            for_each = local.host_env
            content {
              name  = env.key
              value = env.value
            }
          }
          env {
            name  = "DAGSTER_CURRENT_IMAGE" # Image K8sRunLauncher uses for runs
            value = local.image_def
          }
        }
      }
    }
  }
}

resource "kubernetes_service_v1" "definitions" {
  metadata {
    name      = "dagster-definitions"
    namespace = kubernetes_namespace_v1.dagster.metadata[0].name
  }
  spec {
    selector = { app = "dagster-definitions" }
    port {
      port        = 4000
      target_port = 4000
    }
  }
}
