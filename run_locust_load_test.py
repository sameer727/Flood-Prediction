import os
import sys
import time
import subprocess
import psutil
import requests
from playwright.sync_api import sync_playwright

PORT = int(os.environ.get('PORT', '5001'))
BASE_URL = f"http://127.0.0.1:{PORT}"
# Paths are derived from this file, never hardcoded to one machine.
WORKSPACE_DIR = os.path.dirname(os.path.abspath(__file__))
ARTIFACTS_DIR = os.environ.get('ARTIFACTS_DIR') or os.path.join(WORKSPACE_DIR, 'reports', 'loadtest')
LOADTEST_EMAIL = os.environ.get('LOADTEST_EMAIL', 'admin@flood.com')
LOADTEST_PASSWORD = os.environ.get('LOADTEST_PASSWORD', 'admin')

os.makedirs(ARTIFACTS_DIR, exist_ok=True)
os.makedirs(os.path.join(WORKSPACE_DIR, "screenshots"), exist_ok=True)

def free_port(port):
    print(f"Checking for processes on port {port}...")
    for proc in psutil.process_iter(['pid', 'name']):
        try:
            for conn in proc.net_connections(kind='inet'):
                if conn.laddr.port == port:
                    print(f"Found process {proc.pid} ({proc.name()}) using port {port}. Terminating...")
                    proc.terminate()
                    proc.wait(timeout=5)
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.TimeoutExpired) as e:
            pass

def wait_for_server(url, timeout=15):
    start = time.time()
    while time.time() - start < timeout:
        try:
            r = requests.get(url, timeout=1)
            if r.status_code == 200 or r.status_code == 302:
                print(f"Server is up and responding at {url}")
                return True
        except requests.RequestException:
            pass
        time.sleep(0.5)
    print("Server failed to respond within timeout.")
    return False

def main():
    # 1. Clear port 5001
    free_port(PORT)
    
    # 2. Start Flask server
    print("Starting Flask application...")
    python_exe = os.environ.get('PYTHON_EXE') or sys.executable
    log_file_path = os.path.join(WORKSPACE_DIR, "flask_server.log")

    # Locust signs in on every start; disable per-IP throttling for this server.
    server_env = dict(os.environ, PORT=str(PORT), RATE_LIMIT_DISABLED='1',
                      LOADTEST_EMAIL=LOADTEST_EMAIL, LOADTEST_PASSWORD=LOADTEST_PASSWORD)
    log_file = open(log_file_path, "w", encoding='utf-8')
    server_proc = subprocess.Popen(
        [python_exe, "-u", "app.py"],
        cwd=WORKSPACE_DIR,
        env=server_env,
        stdout=log_file,
        stderr=log_file,
        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == 'win32' else 0
    )
    
    if not wait_for_server(BASE_URL):
        time.sleep(1)
        print("Flask server failed to start. Exiting.")
        print(f"Process exit code: {server_proc.poll()}")
        server_proc.kill()
        log_file.close()
        sys.exit(1)
        
    try:
        # 3. Run Locust load test headlessly
        print("Starting headless Locust load test (50 VUs, 30 seconds)...")
        report_html = os.path.join(WORKSPACE_DIR, "locust_report.html")
        
        # Run using python -m locust
        locust_cmd = [
            python_exe, "-m", "locust",
            "-f", "locustfile.py",
            "--headless",
            "-u", "50",
            "-r", "5",
            "--run-time", "30s",
            "--host", BASE_URL,
            "--html", report_html
        ]
        
        locust_proc = subprocess.run(
            locust_cmd,
            cwd=WORKSPACE_DIR,
            env=server_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True
        )
        
        print("Locust load test finished.")
        print(f"Locust stdout:\n{locust_proc.stdout}")
        print(f"Locust stderr:\n{locust_proc.stderr}")
        
    finally:
        # 4. Stop Flask server
        print("Stopping Flask application...")
        try:
            parent = psutil.Process(server_proc.pid)
            for child in parent.children(recursive=True):
                child.kill()
            parent.kill()
        except Exception as e:
            print(f"Error stopping Flask server: {e}")
        log_file.close()
        
    # 5. Capture screenshots using Playwright
    report_html = os.path.join(WORKSPACE_DIR, "locust_report.html")
    if not os.path.exists(report_html):
        print(f"Error: Locust report file not found at {report_html}")
        sys.exit(1)
        
    print("Capturing screenshots of the Locust report...")
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch()
            # Viewport width of 1440px to capture the charts side-by-side or stacked properly
            page = browser.new_page(viewport={"width": 1440, "height": 1080})
            page.goto(f"file:///{os.path.abspath(report_html).replace('\\', '/')}")
            
            # Wait for ECharts to load and animate completely
            print("Waiting for charts to load and animate...")
            page.wait_for_timeout(4000)
            
            # Screenshot 1: Stats table and summary dashboard header
            print("Taking screenshot of Summary / Stats...")
            page.screenshot(path=os.path.join(ARTIFACTS_DIR, "locust_stats.png"))
            page.screenshot(path=os.path.join(WORKSPACE_DIR, "screenshots", "locust_stats.png"))
            
            # Scroll down to charts section
            # Locust charts section is usually located in a tab or a container with ID/class 'charts' or '.charts-container'
            # Let's locate the charts element
            charts_selector = "#charts"
            if page.locator(charts_selector).count() > 0:
                print("Taking cropped screenshot of ECharts graphs...")
                page.locator(charts_selector).scroll_into_view_if_needed()
                page.wait_for_timeout(500)
                # Take screenshot of the charts div
                page.locator(charts_selector).screenshot(path=os.path.join(ARTIFACTS_DIR, "locust_charts.png"))
                page.locator(charts_selector).screenshot(path=os.path.join(WORKSPACE_DIR, "screenshots", "locust_charts.png"))
            else:
                # Fallback to full page or scrolling screenshot if selector not found
                print("Charts selector not found, scrolling down to capture...")
                page.mouse.wheel(0, 600)
                page.wait_for_timeout(1000)
                page.screenshot(path=os.path.join(ARTIFACTS_DIR, "locust_charts.png"))
                page.screenshot(path=os.path.join(WORKSPACE_DIR, "screenshots", "locust_charts.png"))
                
            browser.close()
        print("Screenshots captured successfully.")
        
    except Exception as e:
        print(f"Error capturing screenshots: {e}")
        sys.exit(1)

if __name__ == "__main__":
    main()
