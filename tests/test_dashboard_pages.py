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


