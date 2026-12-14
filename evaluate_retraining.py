"""Compare saved releases on the same deterministic holdout without database writes."""
import argparse
import json
from pathlib import Path
import joblib
import numpy as np
import pandas as pd
from sklearn.model_selection import train_test_split
from train_improved import FEATURES, ROOT, load_data, metrics

parser = argparse.ArgumentParser()
parser.add_argument('candidate', type=Path)
parser.add_argument('--baseline', type=Path, default=ROOT / 'models')
args = parser.parse_args()
df, _ = load_data([ROOT / 'data/flood_dataset.csv'])
Xdev, Xtest, _, ytest = train_test_split(df[FEATURES], df.Target, test_size=.25, stratify=df.Target, random_state=42)
results = {}
for name, folder in [('previous', args.baseline), ('candidate', args.candidate)]:
    model = joblib.load(folder / 'flood_model.pkl')
    preprocessing = joblib.load(folder / 'scaler.save')
    inputs = Xtest if hasattr(preprocessing, 'steps') else Xtest.fillna(Xdev.median())
    scaled = pd.DataFrame(preprocessing.transform(inputs), columns=FEATURES)
    probabilities = model.predict_proba(scaled)[:, 1]
    assert np.isfinite(probabilities).all()
    results[name] = metrics(ytest, probabilities)
meta_path = args.candidate / 'model_meta.json'
meta = json.loads(meta_path.read_text())
meta['previous_model_test_metrics'] = results['previous']
meta['global_data_inventory'] = {'events': 913, 'country_labels': 114, 'used_for_training': False, 'path': 'data/global/gfd_events.csv'}
meta_path.write_text(json.dumps(meta, indent=2, allow_nan=False), encoding='utf-8')
print(json.dumps(results, indent=2))
