# One DigitalOcean droplet running this app under docker compose.
# Modeled on Meridian's own DO terraform, sized for an MVP: ~$6-12/mo all-in.

terraform {
  required_version = ">= 1.5.0"
  required_providers {
    digitalocean = {
      source  = "digitalocean/digitalocean"
      version = "~> 2.0"
    }
    tls = {
      source  = "hashicorp/tls"
      version = "~> 4.0"
    }
  }
  # State is LOCAL by default (terraform.tfstate next to this file). Meridian's
  # one-click runner writes a backend_override.tf with an S3-compatible backend
  # before init — override files are gitignored and never needed locally.
}

provider "digitalocean" {}

resource "tls_private_key" "deploy" {
  algorithm = "ED25519"
}

resource "digitalocean_ssh_key" "deploy" {
  name       = "${var.app_slug}-deploy"
  public_key = tls_private_key.deploy.public_key_openssh
}

resource "digitalocean_droplet" "app" {
  name     = var.app_slug
  region   = var.region
  size     = var.droplet_size
  image    = "ubuntu-24-04-x64"
  ssh_keys = [digitalocean_ssh_key.deploy.fingerprint]
  tags     = ["meridian-vibe", var.app_slug]

  user_data = <<-CLOUDINIT
    #cloud-config
    package_update: true
    runcmd:
      - curl -fsSL https://get.docker.com | sh
      - systemctl enable --now docker
  CLOUDINIT
}

resource "digitalocean_firewall" "app" {
  name        = "${var.app_slug}-fw"
  droplet_ids = [digitalocean_droplet.app.id]

  inbound_rule {
    protocol         = "tcp"
    port_range       = "22"
    source_addresses = ["0.0.0.0/0", "::/0"]
  }
  inbound_rule {
    protocol         = "tcp"
    port_range       = "80"
    source_addresses = ["0.0.0.0/0", "::/0"]
  }
  inbound_rule {
    protocol         = "tcp"
    port_range       = "443"
    source_addresses = ["0.0.0.0/0", "::/0"]
  }
  outbound_rule {
    protocol              = "tcp"
    port_range            = "1-65535"
    destination_addresses = ["0.0.0.0/0", "::/0"]
  }
  outbound_rule {
    protocol              = "udp"
    port_range            = "1-65535"
    destination_addresses = ["0.0.0.0/0", "::/0"]
  }
}
