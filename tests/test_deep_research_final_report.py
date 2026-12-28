import asyncio
import unittest
from unittest.mock import AsyncMock

from src.deep_research import DeepResearcher


class FinalReportTests(unittest.TestCase):
    def test_blank_generations_keep_draft(self):
        for blank in ("", " \n\t"):
            with self.subTest(blank=blank):
                researcher = DeepResearcher("", "")
                researcher._llm = AsyncMock(side_effect=[blank, blank])

                result = asyncio.run(researcher._final_report("What changed?", "Existing draft"))

                self.assertEqual(result, "Existing draft")
                self.assertEqual(researcher._llm.await_count, 2)

    def test_empty_first_generation_uses_successful_expansion(self):
        researcher = DeepResearcher("", "")
        researcher._llm = AsyncMock(side_effect=["", "Expanded report"])

        result = asyncio.run(researcher._final_report("What changed?", "Existing draft"))

        self.assertEqual(result, "Expanded report")
