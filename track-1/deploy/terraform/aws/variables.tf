variable "app_slug" {
  description = "Short DNS-safe app name (set from deploy.env via TF_VAR_app_slug)."
  type        = string
}

variable "instance_type" {
  description = "EC2 instance type — t3.small (~$15/mo) runs a small app + MongoDB comfortably; t3.micro (~$8/mo) works for light demos."
  type        = string
  default     = "t3.small"
}
