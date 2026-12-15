"""The pages must name the model that is actually loaded, not a hardcoded label."""
import os
import sqlite3
import tempfile

import pytest

import app as application
import db as database
import db_setup


def test_model_name_comes_from_the_artifact_not_a_literal():
    """models/flood_model.pkl is a calibrated XGBoost; the pages used to say Random Forest."""
    assert 'XGBoost' in application.ACTIVE_MODEL_NAME, application.ACTIVE_MODEL_NAME
    assert 'Random Forest' not in application.ACTIVE_MODEL_NAME


def test_describe_model_unwraps_the_calibrated_estimator():
    assert application.describe_model(application.model, {}) == 'XGBoost'
    assert application.describe_model(application.model, {'best_model': 'XGBoost regularized'}) \
        == 'XGBoost regularized'
    assert application.describe_model(None, {}) == 'flood model'


@pytest.mark.parametrize('path', ['/', '/model-dashboard', '/dashboard'])
def test_no_page_calls_the_active_model_random_forest(path):
    tmp = tempfile.mkdtemp()
    db_path = os.path.join(tmp, 'label.db')
    conn = sqlite3.connect(db_path)
    db_setup.create_schema(conn)
    conn.execute("INSERT INTO users (User_ID, User_Name, Email, Password, Role, Email_Verified)"
                 " VALUES (1, 'Admin', 'label@example.com', 'x', 'Admin', 1)")
    conn.commit()
    conn.close()
    previous = (database.DATABASE_PATH, database.IS_POSTGRES)
    database.DATABASE_PATH, database.IS_POSTGRES = db_path, False
    database.ensure_schema()
    try:
        client = application.app.test_client()
        with client.session_transaction() as session:
            session['user_id'] = 1
            session['role'] = 'Admin'
            session['email'] = 'label@example.com'
        body = client.get(path).get_data(as_text=True)
    finally:
        database.DATABASE_PATH, database.IS_POSTGRES = previous
    assert 'Random Forest' not in body, f'{path} still prints the old hardcoded label'
    assert 'XGBoost' in body, f'{path} does not name the loaded model'
