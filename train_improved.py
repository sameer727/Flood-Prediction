"""Audited retraining with train-only preprocessing and validation selection."""
import hashlib
import json
import shutil
from datetime import datetime, timezone
from pathlib import Path
import joblib
import numpy as np
import pandas as pd
from sklearn.impute import SimpleImputer
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler
from sklearn.model_selection import train_test_split
from sklearn.metrics import accuracy_score, precision_score, recall_score, f1_score, roc_auc_score, average_precision_score, confusion_matrix
from xgboost import XGBClassifier

ROOT = Path(__file__).resolve().parent
FEATURES = ['Annual Rainfall', 'Seasonal Rainfall', 'Cloud Cover', 'Humidity', 'Temperature', 'River Water Level', 'Drainage Capacity', 'Water Flow', 'Reservoir Level', 'Soil Moisture']


def load_data(paths):
    frames, sources = [], []
    for path in map(Path, paths):
        df = pd.read_csv(path)
        missing = set(FEATURES + ['Target']) - set(df.columns)
        if missing:
            raise ValueError(f'{path}: missing columns: {sorted(missing)}')
        df = df[FEATURES + ['Target']].apply(pd.to_numeric, errors='raise')
        if not df.Target.isin([0, 1]).all() or np.isinf(df[FEATURES].to_numpy()).any():
            raise ValueError('Expected binary labels and finite feature values (missing values allowed)')
        sources.append({'path': str(path), 'rows': len(df), 'sha256': hashlib.sha256(path.read_bytes()).hexdigest()})
        frames.append(df)
    merged = pd.concat(frames, ignore_index=True)
    before = len(merged)
    merged = merged.drop_duplicates()
    duplicates = before - len(merged)
    conflicts = merged.duplicated(FEATURES, keep=False)
    conflicting_rows = int(conflicts.sum())
    merged = merged.loc[~conflicts].reset_index(drop=True)
    if merged[FEATURES].isna().all().any() or merged.Target.nunique() != 2:
        raise ValueError('All features need observations and both target classes are required')
    audit = {'sources': sources, 'input_rows': before, 'usable_rows': len(merged), 'duplicate_rows_removed': duplicates, 'conflicting_rows_removed': conflicting_rows, 'missing_values': merged[FEATURES].isna().sum().to_dict(), 'class_counts': merged.Target.value_counts().to_dict()}
    return merged, audit


def metrics(y, probability):
    pred = probability >= .5
    return {'Accuracy': float(accuracy_score(y, pred)), 'Precision': float(precision_score(y, pred, zero_division=0)), 'Recall': float(recall_score(y, pred, zero_division=0)), 'F1': float(f1_score(y, pred, zero_division=0)), 'ROC_AUC': float(roc_auc_score(y, probability)), 'PR_AUC': float(average_precision_score(y, probability)), 'Confusion_Matrix': confusion_matrix(y, pred, labels=[0, 1]).tolist()}


def main():
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data', nargs='+', default=[str(ROOT / 'data/flood_dataset.csv')])
    parser.add_argument('--output', default=str(ROOT / 'models'))
    args = parser.parse_args()
    df, audit = load_data(args.data)
    print(json.dumps(audit, indent=2), flush=True)
    X, y = df[FEATURES], df.Target.astype(int)
    Xdev, Xtest, ydev, ytest = train_test_split(X, y, test_size=.25, stratify=y, random_state=42)
    Xtrain, Xval, ytrain, yval = train_test_split(Xdev, ydev, test_size=.2, stratify=ydev, random_state=43)
    transform = make_pipeline(SimpleImputer(strategy='median'), StandardScaler())
    transform.fit(Xtrain)
    def transformed(data):
        return pd.DataFrame(transform.transform(data), columns=FEATURES, index=data.index)
    train, val = transformed(Xtrain), transformed(Xval)
    ratio = float((ytrain == 0).sum() / (ytrain == 1).sum())
    candidates = [('XGBoost baseline', 6, 100, .1, ratio), ('XGBoost deeper', 8, 600, .05, ratio), ('XGBoost regularized', 6, 900, .04, 1.0)]
    fitted, comparison = {}, {}
    for name, depth, rounds, rate, weight in candidates:
        print('Training ' + name, flush=True)
        estimator = XGBClassifier(n_estimators=rounds, max_depth=depth, learning_rate=rate, scale_pos_weight=weight, subsample=.85, colsample_bytree=.9, min_child_weight=5, reg_lambda=2, tree_method='hist', n_jobs=4, eval_metric='aucpr', early_stopping_rounds=45, random_state=42)
        estimator.fit(train, ytrain, eval_set=[(val, yval)], verbose=False)
        comparison[name] = metrics(yval, estimator.predict_proba(val)[:, 1])
        fitted[name] = estimator
        print(json.dumps(comparison[name]), flush=True)
    selected = max(comparison, key=lambda name: comparison[name]['PR_AUC'])
    params = fitted[selected].get_params()
    params.pop('early_stopping_rounds', None)
    params['n_estimators'] = fitted[selected].best_iteration + 1
    transform.fit(Xdev)
    final_model = XGBClassifier(**params)
    print(f'Refitting {selected}: {params["n_estimators"]} rounds on {len(Xdev)} rows', flush=True)
    final_model.fit(transformed(Xdev), ydev)
    test = transformed(Xtest)
    probability = final_model.predict_proba(test)[:, 1]
    test_metrics = metrics(ytest, probability)
    output = Path(args.output)
    output.mkdir(parents=True, exist_ok=True)
    prior = None
    if (output / 'flood_model.pkl').exists() and (output / 'scaler.save').exists():
        old_model = joblib.load(output / 'flood_model.pkl')
        old_transform = joblib.load(output / 'scaler.save')
        old_test = pd.DataFrame(old_transform.transform(Xtest.fillna(Xdev.median())), columns=FEATURES)
        prior = metrics(ytest, old_model.predict_proba(old_test)[:, 1])
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    run = output / 'runs' / stamp
    run.mkdir(parents=True)
    meta = {'best_model': selected, 'features_sequence': FEATURES, 'trained_at_utc': stamp, 'test_metrics': test_metrics, 'all_models_comparison': comparison, 'comparison_split': 'validation', 'previous_model_test_metrics': prior, 'data_audit': audit, 'split': {'train': len(Xtrain), 'validation': len(Xval), 'test': len(Xtest), 'final_fit': len(Xdev), 'seed': 42}, 'selection_metric': 'validation PR_AUC', 'parameters': params, 'limitations': ['Random row holdout only; no geographic or temporal validation.', 'Legacy source provenance is unknown; global accuracy is not established.', 'Previous training used full-data preprocessing statistics.']}
    joblib.dump(final_model, run / 'flood_model.pkl')
    joblib.dump(transform, run / 'scaler.save')
    (run / 'model_meta.json').write_text(json.dumps(meta, indent=2), encoding='utf-8')
    loaded = joblib.load(run / 'flood_model.pkl')
    np.testing.assert_allclose(loaded.predict_proba(test.iloc[:32]), final_model.predict_proba(test.iloc[:32]))
    backup = run / 'previous'
    backup.mkdir()
    filenames = ['flood_model.pkl', 'scaler.save', 'model_meta.json', 'roc_curve.png', 'feature_importance.png']
    for filename in filenames:
        if (output / filename).exists():
            shutil.copy2(output / filename, backup / filename)
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    from sklearn.metrics import RocCurveDisplay
    RocCurveDisplay.from_predictions(ytest, probability)
    plt.tight_layout()
    plt.savefig(run / 'roc_curve.png', dpi=140)
    plt.close()
    pd.Series(final_model.feature_importances_, index=FEATURES).sort_values().plot.barh()
    plt.tight_layout()
    plt.savefig(run / 'feature_importance.png', dpi=140)
    plt.close()
    for filename in filenames:
        shutil.copy2(run / filename, output / filename)
    if output.resolve() == (ROOT / 'models').resolve():
        for filename in ['roc_curve.png', 'feature_importance.png']:
            shutil.copy2(run / filename, ROOT / 'static' / filename)
    print(json.dumps({'selected': selected, 'test': test_metrics, 'previous': prior, 'run': str(run)}, indent=2), flush=True)


if __name__ == '__main__':
    main()
