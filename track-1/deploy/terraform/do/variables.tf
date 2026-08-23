variable "app_slug" {
  description = "Short DNS-safe app name (set from deploy.env via TF_VAR_app_slug)."
  type        = string
}

variable "region" {
  description = "DigitalOcean region for the droplet."
  type        = string
  default     = "nyc3"
}

variable "droplet_size" {
  description = "Droplet size — s-1vcpu-1gb (~$6/mo) runs a small app + MongoDB; use s-1vcpu-2gb (~$12/mo) for headroom."
  type        = string
  default     = "s-1vcpu-2gb"
}
