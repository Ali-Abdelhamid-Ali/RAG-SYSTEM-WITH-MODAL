output "private_zone_id" {
  description = "Private application DNS zone."
  value       = aws_route53_zone.private.zone_id
}

output "mode" {
  description = "Selected university connectivity mode."
  value       = var.mode
}
