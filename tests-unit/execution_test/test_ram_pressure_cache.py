from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import torch

from comfy_execution.caching import CacheKeySet, RAMPressureCache


class TestRAMPressureCache(TestCase):
    def setUp(self):
        self.cache = RAMPressureCache(CacheKeySet)
        self.cache.generation = 10000

    def add_entry(self, key, age, size, touched):
        self.cache.cache[key] = SimpleNamespace(outputs=[torch.empty(size, dtype=torch.uint8)])
        self.cache.used_generation[key] = self.cache.generation - age
        self.cache.timestamps[key] = touched

    def release_one(self):
        with patch("comfy_execution.caching.virtual_memory_available", side_effect=[0, 0, 100]):
            self.cache.ram_release(100)

    def test_long_running_queue_preserves_age_weight_without_overflow(self):
        self.add_entry("older", 9000, 1, 3)
        self.add_entry("larger", 8990, 5, 1)
        self.add_entry("active", 0, 100, 2)
        self.release_one()
        self.assertEqual(set(self.cache.cache), {"larger", "active"})

    def test_large_tensor_can_outweigh_a_small_age_difference(self):
        self.add_entry("small", 4, 1, 1)
        self.add_entry("recent", 2, 8, 3)
        self.add_entry("smaller", 2, 4, 2)
        self.release_one()
        self.assertEqual(set(self.cache.cache), {"small", "smaller"})
