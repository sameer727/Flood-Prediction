import os
import random

from locust import HttpUser, task, between

# Load-test credentials must never be hardcoded in the repository.
LOADTEST_EMAIL = os.environ.get('LOADTEST_EMAIL', 'admin@flood.com')
LOADTEST_PASSWORD = os.environ.get('LOADTEST_PASSWORD', 'admin')

class FloodPredictionUser(HttpUser):
    # Simulated pacing between tasks
    wait_time = between(0.1, 0.5)

    def _sign_in(self):
        return self.client.post("/login", data={
            "Email": LOADTEST_EMAIL,
            "Password": LOADTEST_PASSWORD,
            "Remember": "true"
        })

    def on_start(self):
        # Authenticate on startup for the session
        self._sign_in()

    @task(3)
    def home_page(self):
        self.client.get("/")

    @task(1)
    def login_endpoint(self):
        self._sign_in()

    @task(5)
    def predict_endpoint(self):
        states = ['Assam', 'Bihar', 'Kerala', 'West Bengal', 'Gujarat', 'Maharashtra']
        payload = {
            "Annual_Rainfall": random.uniform(1000, 2500),
            "Seasonal_Rainfall": random.uniform(300, 1200),
            "Cloud_Cover": random.uniform(30, 95),
            "Humidity": random.uniform(60, 99),
            "Temperature": random.uniform(20, 35),
            "River_Water_Level": random.uniform(2.0, 9.5),
            "Drainage_Capacity": random.uniform(20, 85),
            "Water_Flow": random.uniform(100, 1000),
            "Reservoir_Level": random.uniform(30, 95),
            "Soil_Moisture": random.uniform(40, 95),
            "State": random.choice(states)
        }
        headers = {"Content-Type": "application/json"}
        self.client.post("/api/predict", json=payload, headers=headers)

    @task(2)
    def history_endpoint(self):
        self.client.get("/history")
