import tempfile
import unittest
from pathlib import Path
import numpy as np
import pandas as pd
from train_improved import FEATURES, load_data, metrics


class TrainingDataTests(unittest.TestCase):
    def test_duplicates_and_conflicting_labels_are_removed_across_sources(self):
        width = len(FEATURES)
        frame = pd.DataFrame([[1]*width+[0], [2]*width+[0], [2]*width+[1], [3]*width+[1]],
                             columns=FEATURES+['Target'])
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/'source.csv'
            frame.to_csv(path, index=False)
            data, audit = load_data([path, path])
        self.assertEqual(len(data), 2)
        self.assertEqual(audit['duplicate_rows_removed'], 4)
        self.assertEqual(audit['conflicting_rows_removed'], 2)

    def test_event_catalog_cannot_be_silently_used_as_training_data(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/'events.csv'
            pd.DataFrame({'latitude': [1], 'longitude': [2]}).to_csv(path, index=False)
            with self.assertRaisesRegex(ValueError, 'missing columns'):
                load_data([path])

    def test_metrics_count_missed_floods(self):
        result = metrics([0, 0, 1, 1], np.array([.1, .2, .4, .8]))
        self.assertEqual(result['Recall'], .5)
        self.assertEqual(result['Confusion_Matrix'], [[2, 0], [1, 1]])


if __name__ == '__main__':
    unittest.main()
