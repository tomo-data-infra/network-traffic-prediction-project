# deploy/terraform-dagster/daemon.tf
# Daemon (sensors, run queue). Exactly one: two daemons would launch every run twice.
resource "kubernetes_deployment_v1" "daemon" {
  metadata {
    name      = "dagster-daemon"
    namespace = kubernetes_namespace_v1.dagster.metadata[0].name
  }
  spec {
    replicas = 1
    strategy {
      type = "Recreate" # Stop the old Pod before starting a new one
    }
    selector {
      match_labels = { app = "dagster-daemon" }
    }
    template {
      metadata {
        labels = { app = "dagster-daemon" }
        annotations = {
          "checksum/dagster-yaml" = sha256(local.dagster_yaml)
        }
      }
      spec {
        service_account_name            = kubernetes_service_account_v1.dagster.metadata[0].name
        automount_service_account_token = true # Creates the run Jobs
        container {
          name              = "dagster-daemon"
          image             = local.image_web
          image_pull_policy = "Never"
          command           = ["dagster-daemon", "run"]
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
          volume_mount {
            name       = "dagster-instance"
            mount_path = "/opt/dagster/dagster_home/dagster.yaml"
            sub_path   = "dagster.yaml"
          }
        }
        volume {
          name = "dagster-instance"
          config_map {
            name = kubernetes_config_map_v1.instance.metadata[0].name
          }
        }
      }
    }
  }
}
