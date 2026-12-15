# deploy/terraform-dagster/webserver.tf
# Web UI (port 3000). dagster.yaml comes from the ConfigMap; workspace.yaml stays the one in image A.
resource "kubernetes_deployment_v1" "webserver" {
  metadata {
    name      = "dagster-webserver"
    namespace = kubernetes_namespace_v1.dagster.metadata[0].name
  }
  spec {
    replicas = 1
    selector {
      match_labels = { app = "dagster-webserver" }
    }
    template {
      metadata {
        labels = { app = "dagster-webserver" }
        annotations = {
          "checksum/dagster-yaml" = sha256(local.dagster_yaml) # Restart Pods when dagster.yaml changes
        }
      }
      spec {
        service_account_name            = kubernetes_service_account_v1.dagster.metadata[0].name
        automount_service_account_token = true # Needed to terminate runs (deletes the run Job)
        container {
          name              = "dagster-webserver"
          image             = local.image_web
          image_pull_policy = "Never"
          command           = ["dagster-webserver", "-h", "0.0.0.0", "-p", "3000", "-w", "workspace.yaml"]
          port {
            container_port = 3000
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
          volume_mount {
            name       = "dagster-instance"
            mount_path = "/opt/dagster/dagster_home/dagster.yaml"
            sub_path   = "dagster.yaml" # Replace only this file; DAGSTER_HOME stays writable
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

resource "kubernetes_service_v1" "webserver" {
  metadata {
    name      = "dagster-webserver"
    namespace = kubernetes_namespace_v1.dagster.metadata[0].name
  }
  spec {
    selector = { app = "dagster-webserver" }
    port {
      port        = 3000
      target_port = 3000
    }
  }
}
