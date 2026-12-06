# One-time model setup (needs internet once; afterwards everything runs offline).
# Pulls the default text+vision model and the embedding model into Ollama.
ollama pull qwen3.5:2b          # default chat + vision model (about 2.7 GB)
ollama pull nomic-embed-text    # embeddings for search (runs on the CPU)
Write-Host "Done. Installed models:"; ollama list
