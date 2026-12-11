import sqlite3
import os

DATABASE_PATH = 'data/flood_prediction.db'

def optimize():
    if not os.path.exists(DATABASE_PATH):
        print(f"Database not found at {DATABASE_PATH}")
        return
        
    print(f"Opening database at {DATABASE_PATH} for tuning...")
    conn = sqlite3.connect(DATABASE_PATH)
    cursor = conn.cursor()
    
    # 1. Enable WAL mode and normal synchronous writes
    print("Enabling WAL (Write-Ahead Logging) mode...")
    cursor.execute("PRAGMA journal_mode=WAL;")
    print("Result:", cursor.fetchone())
    
    print("Setting synchronous mode to NORMAL...")
    cursor.execute("PRAGMA synchronous=NORMAL;")
    
    # 2. Create indexes
    print("Creating indexes on predictions and weather_data tables...")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_predictions_weather_data ON predictions(Weather_Data_ID);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_predictions_user ON predictions(User_ID);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_weather_data_user ON weather_data(User_ID);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_predictions_date ON predictions(Prediction_Date DESC);")
    
    conn.commit()
    conn.close()
    print("Database optimization complete!")

if __name__ == "__main__":
    optimize()
