output "node_role_name" {
  description = "Karpenter EC2 role."
  value       = aws_iam_role.node.name
}

output "instance_profile_name" {
  description = "Precreated instance profile; no IAM creation in controller."
  value       = aws_iam_instance_profile.node.name
}

output "queue_name" {
  description = "Interruption queue for chart settings."
  value       = aws_sqs_queue.interruptions.name
}
