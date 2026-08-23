output "vm_ip" {
  value = digitalocean_droplet.app.ipv4_address
}

output "ssh_private_key" {
  value     = tls_private_key.deploy.private_key_openssh
  sensitive = true
}
