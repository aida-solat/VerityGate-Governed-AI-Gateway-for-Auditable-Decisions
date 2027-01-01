variable "location" {
  default = "westeurope"
}

variable "db_password" {
  type      = string
  sensitive = true
}

variable "pg_sku" {
  default = "B_Standard_B1ms"
}

variable "acr_login_server" {
  type        = string
  description = "Azure Container Registry login server, e.g. veritygate.azurecr.io"
}

variable "max_replicas" {
  default = 5
}

variable "otel_endpoint" {
  default = "http://localhost:4317"
}

variable "app_db_password" {
  description = "Password of veritygate_app, the API's database role. It must not own the schema or bypass row-level security."
  type        = string
  sensitive   = true
}

variable "auth_issuer" {
  description = "https issuer of the access tokens"
  type        = string
}

variable "auth_audience" {
  description = "Audience the access tokens must name"
  type        = string
  default     = "veritygate-api"
}

variable "auth_jwks_url" {
  description = "https URL of the issuer's signing keys"
  type        = string
}
