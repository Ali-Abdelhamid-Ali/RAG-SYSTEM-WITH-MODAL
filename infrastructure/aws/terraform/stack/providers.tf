provider "aws" {
  region = var.region
  default_tags {
    tags = {
      Project     = "rag-assistant"
      Environment = var.environment
      ManagedBy   = "terraform"
    }
  }
}
