import os
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

import ariadne_embeddings as embeddings
import ariadne_mcp
import vault_review as review


class ReviewIntegrationTests(unittest.TestCase):
    def test_retain_publishes_and_removes_only_the_reviewed_revision(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / 'Failed/source.md'
            source.parent.mkdir()
            source.write_text('# Incident\nThe assistant reported an unavailable service.\n', encoding='utf-8')
            digest = review.content_hash(source.read_text(encoding='utf-8'))
            record = {'stable_source_id': 'fixture:one', 'canonical_content_sha256': digest,
                      'title': 'Incident', 'relative_path': 'Failed/source.md'}
            row = {'stable_source_id': 'fixture:one', 'canonical_content_sha256': digest,
                   'path': 'Failed/source.md', 'state_reference': 'state.json', 'reason': 'source_context_mismatch'}
            library = root / '00_System/library.json'
            library.parent.mkdir()
            library.write_text('[]', encoding='utf-8')
            embeddings.build_index(root, [], embed=lambda *_: [0.1, 0.2])
            with patch.object(ariadne_mcp, 'ROOT', root), patch.object(ariadne_mcp, 'CORPUS_ROOTS', [root / 'Processed']), \
                 patch.object(review, 'current_unresolved', return_value=[row]), \
                 patch.object(review, 'source_record', return_value=(record, {}, {})), \
                 patch('vault_review_index.admitted_review_index', return_value=nullcontext()), \
                 patch.object(embeddings, 'ollama_embed_many', side_effect=lambda texts, *_a, **_kw: [[0.1, 0.2] for _ in texts]) as embed:
                report = review.resolve(root, review.key(row), 'retain')
                self.assertEqual(report['operation_status'], 'complete', report)
                self.assertTrue(report['retrieval']['verified'])
                self.assertTrue(report['review_resolved'])
                self.assertEqual(review.queue(root), [])
                self.assertTrue(source.is_file())
                self.assertEqual(embed.call_count, 1)
                with self.assertRaises(ValueError):
                    review.resolve(root, review.key(row), 'retain')
                self.assertEqual(embed.call_count, 1)


if __name__ == '__main__':
    unittest.main()
