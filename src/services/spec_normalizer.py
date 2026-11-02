"""Spec Normalizer (PRD §21.4). Scaffold only — no logic.

Planned: messy text -> standard spec fields, e.g.
  "16GB DDR4" -> ram_gb=16 ; "512 SSD" -> storage_gb=512, storage_type=SSD
  "i5 1135G7" -> "Intel Core i5-1135G7" ; "RTX3050" -> "NVIDIA GeForce RTX 3050 Laptop"
"""
