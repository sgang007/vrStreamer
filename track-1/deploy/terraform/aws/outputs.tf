output "vm_ip" {
  value = aws_eip.app.public_ip
}

output "ssh_private_key" {
  value     = tls_private_key.deploy.private_key_openssh
  sensitive = true
}
