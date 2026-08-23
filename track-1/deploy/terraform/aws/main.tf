# One EC2 instance running this app under docker compose, in the default VPC.
# Modeled on Meridian's own AWS terraform, sized for an MVP: ~$8-15/mo all-in.

terraform {
  required_version = ">= 1.5.0"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.0"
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

provider "aws" {}

data "aws_ssm_parameter" "ubuntu_ami" {
  name = "/aws/service/canonical/ubuntu/server/24.04/stable/current/amd64/hvm/ebs-gp3/ami-id"
}

data "aws_vpc" "default" {
  default = true
}

resource "tls_private_key" "deploy" {
  algorithm = "ED25519"
}

resource "aws_key_pair" "deploy" {
  key_name   = "${var.app_slug}-deploy"
  public_key = tls_private_key.deploy.public_key_openssh
}

resource "aws_security_group" "app" {
  name        = "${var.app_slug}-sg"
  description = "SSH + HTTP(S) for ${var.app_slug}"
  vpc_id      = data.aws_vpc.default.id

  dynamic "ingress" {
    for_each = [22, 80, 443]
    content {
      from_port   = ingress.value
      to_port     = ingress.value
      protocol    = "tcp"
      cidr_blocks = ["0.0.0.0/0"]
    }
  }
  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
}

resource "aws_instance" "app" {
  ami                    = data.aws_ssm_parameter.ubuntu_ami.value
  instance_type          = var.instance_type
  key_name               = aws_key_pair.deploy.key_name
  vpc_security_group_ids = [aws_security_group.app.id]

  root_block_device {
    volume_size = 20
    volume_type = "gp3"
  }

  user_data = <<-CLOUDINIT
    #cloud-config
    package_update: true
    runcmd:
      - curl -fsSL https://get.docker.com | sh
      - systemctl enable --now docker
      - usermod -aG docker ubuntu
  CLOUDINIT

  tags = {
    Name    = var.app_slug
    Project = "meridian-vibe"
  }
}

# Stable public IP that survives instance stop/start — this is the persistent link.
resource "aws_eip" "app" {
  instance = aws_instance.app.id
  tags     = { Name = var.app_slug }
}
