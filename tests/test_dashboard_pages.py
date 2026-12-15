"""Model-performance dashboard and the flood atlas pages."""
import pytest
import app

pytestmark = pytest.mark.usefixtures("seeded_database")



def _client(role='Normal User'):
    client = app.app.test_client()
    with client.session_transaction() as session:
        session['user_id'] = 1
        session['role'] = role
        session['email'] = 'viewer@example.com'
    return client


def test_pages_require_login():
    assert app.app.test_client().get('/model-performance').status_code == 302
    assert app.app.test_client().get('/atlas').status_code == 302


def test_model_performance_shows_measured_numbers():
    html = _client().get('/model-performance').data.decode('utf-8', 'replace')
    assert app.ACTIVE_MODEL_NAME in html, 'the active model name must be shown'
    assert 'ROC AUC' in html and 'PR AUC' in html
    assert 'provisional' in html.lower(), 'curated labels must be marked provisional'


def test_atlas_lists_every_state_with_its_gauge():
    html = _client().get('/atlas').data.decode('utf-8', 'replace')
    for state in ('Assam', 'Kerala', 'Rajasthan', 'Sikkim'):
        assert state in html
    assert 'p80' in html and 'p95' in html, 'gauge thresholds must be visible'
    assert html.count('atlas-card') >= 30


def test_atlas_cards_carry_coordinates_for_the_outlook():
    html = _client().get('/atlas').data.decode('utf-8', 'replace')
    assert 'data-lat=' in html and 'data-lon=' in html
    assert '/api/river-outlook' in html
