
import argparse
import sys
import os
import re
import shutil
import glob
from selenium import webdriver
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from webdriver_manager.chrome import ChromeDriverManager
import requests
import urllib.parse
import json
try:
    from PIL import Image, ImageOps, ImageFilter
    import ddddocr
except ImportError as e:
    # Fallback if dependencies aren't installed yet
    print(f"⚠️ Warning: OCR dependencies check failed: {e}")
    Image = None
    ddddocr = None

# CRITICAL: Global Timeout for Slow Server/Network
# This must affect urllib3 inside Selenium and requests
import socket
import time
socket.setdefaulttimeout(600) 



def reset_tor_identity():
    """
    Sends a signal to Tor ControlPort to request a new identity (IP rotation).
    """
    import socket
    s = None
    try:
        print("🧅 Requesting new Tor identity (IP rotation)...")
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(10)
        s.connect(("127.0.0.1", 9051))
        s.send(b'AUTHENTICATE ""\r\n')
        response = s.recv(1024)
        if b"250" in response:
            s.send(b'SIGNAL NEWNYM\r\n')
            response = s.recv(1024)
            if b"250" in response:
                print("✅ Tor identity reset successful.")
                time.sleep(3) # Wait for circuit to establish
                return True
        print(f"⚠️ Tor control port response: {response}")
    except Exception as e:
        print(f"⚠️ Failed to reset Tor identity: {e}")
    finally:
        try:
            if s:
                s.close()
        except Exception:
            pass
    return False

def navigate_to_url_with_retry(driver, url, max_retries=5, wait_time=5, page_load_timeout=None):
    """
    Navigates to a URL with retry logic to handle transient network errors
    like ERR_CONNECTION_RESET or ERR_CONNECTION_TIMED_OUT.
    """
    from selenium.common.exceptions import WebDriverException, TimeoutException
    
    retryable_errors = (
        "connection_reset",
        "err_connection_closed",
        "err_connection_timed_out",
        "err_timed_out",
        "timed_out",
        "timed out",
        "timeout",
        "chrome error page",
        "socks_connection_failed",
        "socks_server_responded",
        "err_empty_response",
        "err_network_changed",
        "err_tunnel_connection_failed",
        "err_proxy_connection_failed",
        "err_connection_refused",
        "err_name_not_resolved",
        "cannot determine loading status",
        "read timed out",
    )

    if page_load_timeout is None:
        # Use 60s timeout for login page so dead/blocked Tor circuits fail fast and rotate,
        # and 480s for heavy authenticated portal queries (e.g. IMFL/CS reports).
        page_load_timeout = 60 if "site/login" in (url or "").lower() else 480
    
    for attempt in range(1, max_retries + 1):
        try:
            print(f"   🚀 Navigating to {url} (Attempt {attempt}/{max_retries})...")
            try:
                driver.set_page_load_timeout(page_load_timeout)
            except Exception:
                pass
            driver.get(url)
            try:
                driver.set_page_load_timeout(300)
            except Exception:
                pass
            
            # CRITICAL: Check if we landed on a Chrome Error Page
            # Selenium driver.get() returns successful even if it's an internal error page.
            try:
                page_src = driver.page_source
                if "Copyright 2017 The Chromium Authors" in page_src or "ERR_" in page_src or "This site can’t be reached" in page_src or "This site can't be reached" in page_src:
                     import re
                     err_match = re.search(r'ERR_[A-Z0-9_]+', page_src)
                     err_code = err_match.group(0) if err_match else "UNKNOWN_ERROR"
                     print(f"   ⚠️ Chrome Error Page Detected (Validation Failed). Title: '{driver.title}', Code: {err_code}")
                     raise WebDriverException(f"Chrome Error Page Detected (Code: {err_code}, Title: {driver.title})")
            except Exception as valid_e:
                # If we raised above, re-raise to trigger retry
                if "Chrome Error Page" in str(valid_e):
                    raise valid_e
                pass

            return True

        except (WebDriverException, TimeoutException) as e:
            try:
                driver.set_page_load_timeout(300)
            except Exception:
                pass
            error_msg = str(e).lower()
            # If renderer timed out on a slow portal page, check if the target DOM actually finished loading
            if ("stockdispatch" in (url or "").lower() or "tpdet_stockrec" in (url or "").lower()) and ("renderer" in error_msg or "timeout" in error_msg or "timed out" in error_msg):
                try:
                    if len(driver.find_elements(By.ID, "datepicker")) > 0 or len(driver.find_elements(By.ID, "from_date")) > 0:
                        print("   ℹ️ Page DOM is ready despite renderer timeout; continuing.")
                        return True
                except Exception:
                    pass

            if any(err_token in error_msg for err_token in retryable_errors):
                short_err = str(e).splitlines()[0] if str(e) else str(e)
                print(f"   ⚠️ Navigation failed (Attempt {attempt}/{max_retries}): {short_err}")
                
                # Request a new Tor IP before retrying
                if os.environ.get("USE_TOR_PROXY", "").lower() == "true":
                    reset_tor_identity()
                
                if attempt < max_retries:
                    print(f"   ♻️ Retrying in {wait_time}s...")
                    try:
                        driver.execute_script("window.stop();")
                    except Exception:
                        pass
                    time.sleep(wait_time)
                else:
                    print("   ❌ Max navigation retries reached.")
                    raise e
            else:
                # If it's a different error, raise immediately
                raise e
    return False 

# --- CONFIGURATION ---
CHROME_DRIVER_VERSION = "114.0.5735.90" # Example default

def parse_arguments():
    """
    Parses common arguments for the liquor bond automation scripts.
    """
    parser = argparse.ArgumentParser(description="Liquor Bond Automation Script")
    
    parser.add_argument("--day", type=str, help="Specific day to generate report for (e.g., '18').")
    parser.add_argument("--auto", action="store_true", help="Run in auto-mode (New Rows/Today) without asking.")
    parser.add_argument("--cleanup", action="store_true", help="Run cleanup mode without asking.")
    parser.add_argument("--headless", action="store_true", default=True,
                        help="Run browser in headless mode (default).")
    parser.add_argument("--no-headless", dest="headless", action="store_false",
                        help="Disable headless mode and show the browser (for debugging).")
    parser.add_argument("--start_date", type=str, help="Start date (DD-MM-YYYY).")
    parser.add_argument("--end_date", type=str, help="End date (DD-MM-YYYY).")
    parser.add_argument("--daily", action="store_true", help="Force report generation for the entire day (ignoring 'new rows' logic).")
    parser.add_argument("--yesterday", action="store_true", help="Generate report for the previous day.")
    parser.add_argument("--no-telegram", action="store_true", help="Disable sending Telegram reports.")
    
    return parser.parse_args()

def load_config():
    """
    Loads configuration credentials with priority:
    1. Environment Variables (GitHub Secrets / Production)
    2. config/config.json (Local Development)
    """
    config = {}
    
    # 1. Try Config File first (as base)
    CONFIG_POSSIBLE = ["../config/config.json", "./config/config.json", "config/config.json"]
    config_file_path = next((p for p in CONFIG_POSSIBLE if os.path.exists(p)), None)
    
    if config_file_path:
        try:
            with open(config_file_path, "r") as f:
                config = json.load(f)
            print(f"✅ Loaded local config from: {config_file_path}")
        except Exception as e:
            print(f"⚠️ Error reading config file: {e}")

    # Special Handling for PORTAL_URL (Legacy Support: script expects 'portal_url' lowercase)
    portal_env = os.environ.get("PORTAL_URL") or os.environ.get("portal_url")
    if portal_env:
        config["portal_url"] = portal_env
        masked_val = portal_env[:8] + "..." if portal_env else "EMPTY"
        print(f"🔐 Using Environment Variable for: portal_url (Value: {masked_val})")

    # Handle other variables (Direct mapping)
    env_vars = [
        "IMFL_USERNAME", "IMFL_PASSWORD", 
        "CS_USERNAME", "CS_PASSWORD", 
        "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", 
        "SCRAPER_API_KEY", "USE_TOR_PROXY",
        "INDIAN_PROXY", "USE_INDIAN_PROXY"
    ]
    
    for var in env_vars:
        env_val = os.environ.get(var)
        if env_val:
            config[var] = env_val
            if "PASSWORD" in var or "TOKEN" in var or "KEY" in var:
                 masked_val = env_val[:2] + "****" if env_val else "EMPTY"
                 print(f"🔐 Using Environment Variable for: {var} (Value: {masked_val})")
            else:
                 print(f"🔐 Using Environment Variable for: {var} (Value: {env_val})")
        else:
             # Only print warning if not already in config (from file) to avoid noise
             if var not in config and var not in ["USE_TOR_PROXY", "SCRAPER_API_KEY", "INDIAN_PROXY", "USE_INDIAN_PROXY"]: # Optional vars
                 print(f"⚠️ Environment Variable {var} is missing.")
            
    return config

def setup_driver(headless=False):
    """
    Initializes and returns a Selenium WebDriver.
    Includes Retry Logic for slow servers.
    """
    # Load config to check for Proxy
    config = load_config()
    
    chrome_options = webdriver.ChromeOptions()
    chrome_options.add_argument("--start-maximized")
    
    # DIRECT CONNECTION (No Proxies Required for GCP)
    # The Google Cloud Server IP is fully unblocked natively.
    chrome_options.add_argument("--no-sandbox")
    chrome_options.add_argument("--disable-dev-shm-usage")
    chrome_options.add_argument("--disable-gpu")
    chrome_options.add_argument("--disable-extensions") # Speed up
    chrome_options.add_argument("--dns-prefetch-disable") # Speed up
    chrome_options.add_argument("--disable-software-rasterizer")
    chrome_options.add_argument("user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
    chrome_options.add_argument("--ignore-certificate-errors")

    # SCRAPER_API_KEY CONFIGURATION
    proxy_options = None
    wire_webdriver = None
    scraper_api_key = config.get("SCRAPER_API_KEY")
    if scraper_api_key:
        print("🕵️‍♂️ SCAPER API DETECTED: Routing traffic through ScraperAPI Proxy Tunnel.")
        try:
            from seleniumwire import webdriver as wire_webdriver
        except ImportError:
            print("⚠️ seleniumwire not installed. Falling back to standard selenium (ScraperAPI proxy disabled).")
            wire_webdriver = None
        if wire_webdriver:
            proxy_options = {
                'proxy': {
                    'http': f'http://scraperapi.country_code=in:{scraper_api_key}@proxy-server.scraperapi.com:8001',
                    'https': f'http://scraperapi.country_code=in:{scraper_api_key}@proxy-server.scraperapi.com:8001',
                    'no_proxy': 'localhost,127.0.0.1'
                }
            }

    # INDIAN PROXY / SOCKS5 / TOR CONFIGURATION
    if os.environ.get("INDIAN_PROXY") or config.get("INDIAN_PROXY"):
        indian_proxy = os.environ.get("INDIAN_PROXY") or config.get("INDIAN_PROXY")
        print(f"🇮🇳 INDIAN PROXY ENABLED: Configuring Chrome to use {indian_proxy}")
        chrome_options.add_argument(f"--proxy-server={indian_proxy}")
        chrome_options.add_argument("--proxy-bypass-list=<-loopback>")
    elif os.environ.get("SOCKS5_PROXY"):
        socks_proxy = os.environ.get("SOCKS5_PROXY")
        print(f"🌐 SOCKS5 PROXY ENABLED: Configuring Chrome to use {socks_proxy}")
        chrome_options.add_argument(f"--proxy-server={socks_proxy}")
        chrome_options.add_argument("--proxy-bypass-list=<-loopback>")
    elif config.get("USE_TOR_PROXY") == "true" or os.environ.get("USE_TOR_PROXY") == "true":
        print("🧅 TOR PROXY ENABLED: Configuring Chrome to use SOCKS5 127.0.0.1:9050")
        chrome_options.add_argument("--proxy-server=socks5://127.0.0.1:9050")
        # CRITICAL: Bypass proxy for localhost to allow ChromeDriver to talk to Chrome
        chrome_options.add_argument("--proxy-bypass-list=<-loopback>")
    
    # PAGE LOAD STRATEGY: Eager (Waits for DOM only, ignores slow images/styles)
    # This is critical for slow portals to avoid timeouts
    chrome_options.page_load_strategy = 'eager'
    
    # chrome_options.add_argument("--remote-debugging-port=9222") # REMOVED: Fixed port causes collisions on local runs
    
    # Use unique user-data-dir to prevent profile locking/crashing
    import tempfile
    user_data_dir = tempfile.mkdtemp()
    chrome_options.add_argument(f"--user-data-dir={user_data_dir}")

    # Crash prevention
    chrome_options.add_argument("--no-zygote")

    if headless:
        chrome_options.add_argument("--headless=new")
        chrome_options.add_argument("--window-size=1920,1080")

    # Suppress logging
    chrome_options.add_argument("--log-level=0") # Changed from 3 to 0
    
    # Resolve Chrome binary:
    # On CI (GitHub Actions), prioritize google-chrome-stable (installed by setup-chrome action)
    # to avoid mismatch with snap/dev chromium-browser builds.
    env_chrome_bin = os.environ.get("CHROME_BIN")
    if os.environ.get("CI"):
        possible_bins = ["/usr/bin/google-chrome-stable", "/usr/bin/google-chrome", "/usr/bin/chromium-browser", "/usr/bin/chromium"]
    else:
        possible_bins = ["/usr/bin/chromium-browser", "/usr/bin/chromium", "/usr/bin/google-chrome-stable", "/usr/bin/google-chrome"]
    if env_chrome_bin:
        possible_bins.insert(0, env_chrome_bin)
    found_bin = None
    for b in possible_bins:
        if shutil.which(b): 
            found_bin = b
            break
            
    if found_bin and headless: # Only force binary on server/headless
        chrome_options.binary_location = found_bin
        print(f"🔧 Using Chrome Binary: {found_bin}")

    # Aggressive Speed & Timeout Optimizations for Low-Resource Server
    chrome_options.add_argument("--disable-background-networking")
    chrome_options.add_argument("--disable-client-side-phishing-detection")
    chrome_options.add_argument("--disable-default-apps")

    # (ScraperAPI configuration cleaned up from here to remove duplication)

    # RETRY LOGIC (For slow free-tier servers)
    import socket
    socket.setdefaulttimeout(600) # 10 Minutes Timeout for Server
    
    max_retries = 3
    for attempt in range(1, max_retries + 1):
        try:
            print(f"   🚀 Launching Chrome (Attempt {attempt}/{max_retries})...")
            
            # AGGRESSIVE CLEANUP: Kill any stuck chrome processes from previous attempts
            if sys.platform == "linux":
                try:
                    import subprocess
                    subprocess.run(["pkill", "-f", "chrome"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    subprocess.run(["pkill", "-f", "chromium"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                except: pass

            # 0. CI/CD Environment (Github Actions) - Use WebDriverManager with native Selenium Manager fallback
            # Github Actions sets 'CI' env var. We want standard manager there.
            if os.environ.get('CI'):
                print("      🌍 CI Environment detected (Github Actions). Using WebDriverManager...")
                
                try:
                    # If proxy_options exist, wire_webdriver injects them. Otherwise it works exactly like standard selenium.
                    if proxy_options:
                         driver = wire_webdriver.Chrome(service=Service(ChromeDriverManager().install()), options=chrome_options, seleniumwire_options=proxy_options)
                    else:
                         driver = webdriver.Chrome(service=Service(ChromeDriverManager().install()), options=chrome_options)
                except Exception as manager_err:
                    print(f"      ⚠️ WebDriverManager failed on CI ({manager_err}). Falling back to native Selenium Manager...")
                    if proxy_options:
                         driver = wire_webdriver.Chrome(options=chrome_options, seleniumwire_options=proxy_options)
                    else:
                         driver = webdriver.Chrome(options=chrome_options)
                
                # CRITICAL: INCREASE TIMEOUTS FOR TOR / CI
                driver.set_page_load_timeout(600)
                driver.set_script_timeout(600)
                try:
                    driver.command_executor.set_timeout(600)
                except: pass
                
                return driver

            # 1. Try System Driver (Ubuntu/Server - Best Stability)
            # We check both standard Ubuntu and GitHub Actions pre-installed paths
            possible_driver_paths = ["/usr/bin/chromedriver", "/usr/local/bin/chromedriver"]
            system_driver_path = next((p for p in possible_driver_paths if os.path.exists(p)), None)
            if sys.platform == "linux" and system_driver_path:
                try:
                    print(f"      🔧 Using Hardcoded System Driver: {system_driver_path}")
                    chrome_options.add_argument("--no-sandbox")
                    chrome_options.add_argument("--disable-dev-shm-usage")
                    
                    service = Service(executable_path=system_driver_path)
                    
                    if proxy_options:
                        driver = wire_webdriver.Chrome(service=service, options=chrome_options, seleniumwire_options=proxy_options)
                    else:
                        driver = webdriver.Chrome(service=service, options=chrome_options)

                    driver.set_page_load_timeout(600) 
                    driver.set_script_timeout(600)
                    
                    try:
                        driver.command_executor.set_timeout(600)
                    except: pass
                    
                    return driver
                except Exception as sys_err:
                     print(f"      ⚠️ System Driver failed: {sys_err}.")

            # 2. Fallback to WebDriverManager (Mac/Local Only) with native Selenium Manager fallback
            print("      ⚠️ Linux System Driver not found/used. Using WebDriverManager (Mac/Local)...")
            try:
                if proxy_options:
                    driver = wire_webdriver.Chrome(service=Service(ChromeDriverManager().install()), options=chrome_options, seleniumwire_options=proxy_options)
                else:
                    driver = webdriver.Chrome(service=Service(ChromeDriverManager().install()), options=chrome_options)
            except Exception as manager_err:
                print(f"      ⚠️ WebDriverManager failed ({manager_err}). Falling back to native Selenium Manager...")
                if proxy_options:
                    driver = wire_webdriver.Chrome(options=chrome_options, seleniumwire_options=proxy_options)
                else:
                    driver = webdriver.Chrome(options=chrome_options)
                
            driver.set_page_load_timeout(300)
            return driver
            
        except Exception as e:
            print(f"      ❌ Attempt {attempt} failed: {e}")
            print("      ♻️ Retrying in 10s...")
            import time
            time.sleep(10) # Wait before retrying
            
    raise Exception(f"❌ Failed to launch Chrome after {max_retries} attempts.")

def solve_captcha_ocr(driver, captcha_element_id="loginCaptcha"):
    """
    Solves the captcha using ddddocr (pure-python OCR library).
    Returns the solved captcha string if successful.
    Returns None otherwise.
    Cleans up debug images automatically.
    """
    try:
        import ddddocr
    except ImportError:
        ddddocr = None

    if not ddddocr:
        print("⚠️ ddddocr not installed. Will fallback to manual entry.")
        has_ddddocr = False
    else:
        has_ddddocr = True

    screenshot_path = "captcha_temp.png"
    
    try:
        from selenium.webdriver.support.ui import WebDriverWait
        from selenium.webdriver.support import expected_conditions as EC
        
        # Ensure login modal is open and inputs are visible
        try:
            user_input = driver.find_elements(By.ID, "LoginForm_username")
            if not user_input or not user_input[0].is_displayed():
                login_btn = driver.find_elements(By.XPATH, "//button[contains(@class, 'header-login-btn') or contains(text(), 'Login')]")
                if login_btn:
                    driver.execute_script("arguments[0].click();", login_btn[0])
                    time.sleep(1.5)
        except: pass

        wait = WebDriverWait(driver, 15)
        try:
            captcha_img = wait.until(EC.visibility_of_element_located((By.ID, captcha_element_id)))
        except:
            try:
                captcha_img = wait.until(EC.visibility_of_element_located((By.XPATH, "//img[contains(@src, 'captcha')]")))
            except:
                print("⚠️ Could not locate visible Captcha Image element for OCR.")
                return None

        for _ in range(30):
            try:
                is_loaded = driver.execute_script(
                    "return arguments[0].complete && typeof arguments[0].naturalWidth != 'undefined' && arguments[0].naturalWidth > 0;",
                    captcha_img
                )
                if captcha_img.is_displayed() and captcha_img.size.get('width', 0) > 10 and is_loaded:
                    break
            except Exception:
                pass
            time.sleep(0.5)

        image_bytes = None
        try:
            captcha_img.screenshot(screenshot_path)
            if os.path.exists(screenshot_path) and os.path.getsize(screenshot_path) >= 100:
                with open(screenshot_path, "rb") as f:
                    image_bytes = f.read()
            else:
                raise Exception("Screenshot file missing or too small")
        except Exception as e_ss:
            # High-fidelity fallback 1: Canvas Base64 extraction directly from DOM memory
            try:
                import base64
                b64_str = driver.execute_script("""
                    var img = arguments[0];
                    if (!img) return null;
                    var canvas = document.createElement('canvas');
                    canvas.width = img.naturalWidth || img.width || 120;
                    canvas.height = img.naturalHeight || img.height || 40;
                    var ctx = canvas.getContext('2d');
                    ctx.drawImage(img, 0, 0);
                    return canvas.toDataURL('image/png').split(',')[1];
                """, captcha_img)
                if b64_str:
                    image_bytes = base64.b64decode(b64_str)
                    with open(screenshot_path, "wb") as f:
                        f.write(image_bytes)
            except Exception:
                image_bytes = None

            if not image_bytes:
                print(f"   ⚠️ Element screenshot failed: {e_ss}. Using Full Page Crop fallback...")
                full_screenshot_path = "full_page_debug.png"
                driver.save_screenshot(full_screenshot_path)
                image = Image.open(full_screenshot_path)
                try:
                    location = captcha_img.location
                    size = captcha_img.size
                    left = location['x'] - 5
                    top = location['y'] - 5
                    right = location['x'] + size['width'] + 5
                    bottom = location['y'] + size['height'] + 5
                    image = image.crop((left, int(top), int(right), int(bottom)))
                except:
                    print("   ⚠️ Dynamic crop failed. Using fixed fallback box.")
                    image = image.crop((700, 300, 900, 400))
                image.save(screenshot_path)
                try: os.remove(full_screenshot_path) 
                except: pass
        
        if not has_ddddocr:
            print(f"   🖼️  Captcha saved to: {os.path.abspath(screenshot_path)}")
            try:
                import subprocess
                subprocess.run(["open", screenshot_path])
            except: pass
            manual_code = input("   ⌨️  Please enter the CAPTCHA code shown in the image (or blank to retry): ")
            return manual_code.strip() if manual_code.strip() else None

        ocr = ddddocr.DdddOcr(show_ad=False)
        with open(screenshot_path, 'rb') as f:
            image_bytes = f.read()
        
        final_text = ocr.classification(image_bytes)
        
        if final_text and len(final_text) in [5, 6]:
             print(f"🤖 ddddocr Final Decision: '{final_text}'")
             return final_text
        else:
             print(f"   -> ddddocr returned invalid candidate: '{final_text}'. OCR failed safely.")
             return None

    except Exception as e:
        print(f"⚠️ OCR Failed: {e}")
        return None
    
    finally:
        try:
            if os.path.exists(screenshot_path):
                os.remove(screenshot_path)
            for f in glob.glob("captcha_debug_*.png"):
                os.remove(f)
        except Exception as cleanup_err:
             print(f"   ⚠️ Cleanup warning: {cleanup_err}")

def is_logged_in(driver):
    """
    Strictly checks if the current session is authenticated/logged in.
    Guarantees NO false positives on the login page.
    """
    try:
        url = (driver.current_url or "").lower()
        if "site/login" in url or "site%2flogin" in url:
            return False
            
        if driver.find_elements(By.ID, "LoginForm_username") or driver.find_elements(By.ID, "LoginForm_password"):
            return False

        if "/dashboard" in url or "wholesaledealer" in url or "param=stockdispatch" in url or "tpdet_stockrec" in url or "/report/index" in url:
            return True
            
        logout_elements = driver.find_elements(By.XPATH, "//a[contains(@href, 'site/logout') or contains(@href, 'logout') or normalize-space(text())='Logout' or normalize-space(text())='Sign Out'] | //form[contains(@action, 'logout')]")
        if logout_elements:
            return True

        title = (driver.title or "").lower()
        if "dashboard" in title:
            return True
    except:
        pass
    return False

def login_to_portal(driver, portal_url, username, password, max_retries=15):
    """
    Robust login implementation with up to max_retries attempts,
    OCR candidate validation, fast captcha refresh, and verified 2-step AJAX session checks.
    """
    from selenium.webdriver.common.by import By
    from selenium.webdriver.support.ui import WebDriverWait
    from selenium.webdriver.support import expected_conditions as EC

    wait = WebDriverWait(driver, 20)
    login_success = False
    last_ocr_code = None
    consecutive_same_ocr = 0

    for attempt in range(max_retries):
        if is_logged_in(driver):
            print(f"✅ Already logged in / Session active on {driver.current_url}.")
            return True

        print(f"🔐 Login attempt {attempt + 1}/{max_retries} for user: {username}...")
        try:
            # Check if login modal is already open on the login page from a previous attempt
            curr_url = (driver.current_url or "").lower()
            existing_user_inputs = driver.find_elements(By.ID, "LoginForm_username")
            modal_already_open = (
                "site/login" in curr_url
                and existing_user_inputs
                and existing_user_inputs[0].is_displayed()
            )

            if modal_already_open and attempt > 0:
                # Refresh captcha via AJAX button instead of reloading the full 575KB page
                try:
                    refresh_btns = [b for b in driver.find_elements(By.ID, "refreshCaptcha") if b.is_displayed()]
                    captcha_imgs = [i for i in driver.find_elements(By.ID, "loginCaptcha") if i.is_displayed()]
                    old_src = captcha_imgs[0].get_attribute("src") if captcha_imgs else None
                    if refresh_btns:
                        driver.execute_script("arguments[0].click();", refresh_btns[0])
                        src_changed = False
                        for _ in range(10):
                            time.sleep(0.4)
                            new_src = captcha_imgs[0].get_attribute("src") if captcha_imgs else None
                            if new_src and new_src != old_src:
                                src_changed = True
                                break
                        if not src_changed:
                            print("   ⚠️ #refreshCaptcha did not update captcha src. Reloading page...")
                            navigate_to_url_with_retry(driver, portal_url, max_retries=2, wait_time=3, page_load_timeout=30)
                            time.sleep(2)
                    else:
                        navigate_to_url_with_retry(driver, portal_url, max_retries=2, wait_time=3, page_load_timeout=30)
                        time.sleep(2)
                except Exception:
                    navigate_to_url_with_retry(driver, portal_url, max_retries=2, wait_time=3, page_load_timeout=30)
                    time.sleep(2)
            else:
                navigate_to_url_with_retry(driver, portal_url, max_retries=2, wait_time=3, page_load_timeout=30)
                time.sleep(2)

            if is_logged_in(driver):
                print(f"✅ Session active on {driver.current_url}.")
                return True
            
            try:
                temp_user = driver.find_elements(By.ID, "LoginForm_username")
                if not temp_user or not temp_user[0].is_displayed():
                    try:
                        login_btn = wait.until(EC.element_to_be_clickable((By.XPATH, "//button[contains(@class, 'header-login-btn') or contains(text(), 'Login')]")))
                        driver.execute_script("arguments[0].click();", login_btn)
                        time.sleep(2)
                    except Exception:
                        pass
            except Exception:
                pass

            user_elem = wait.until(EC.presence_of_element_located((By.ID, "LoginForm_username")))
            user_elem.clear()
            user_elem.send_keys(username)
            
            pwd_box = driver.find_element(By.ID, "LoginForm_password")
            try:
                driver.execute_script("arguments[0].removeAttribute('readonly')", pwd_box)
            except Exception:
                pass
            pwd_box.clear()
            pwd_box.send_keys(password)
            # Trigger blur so portal's checkotprequire() AJAX completes while OCR runs
            try:
                driver.execute_script("arguments[0].dispatchEvent(new Event('blur'));", pwd_box)
            except Exception:
                pass
            
            code = solve_captcha_ocr(driver)
            if code:
                if code == last_ocr_code:
                    consecutive_same_ocr += 1
                    if consecutive_same_ocr >= 2:
                        print(f"   ⚠️ Stale captcha detected (code '{code}' repeated {consecutive_same_ocr + 1}x). Force reloading login page...")
                        navigate_to_url_with_retry(driver, portal_url, max_retries=3, wait_time=4)
                        time.sleep(2)
                    if consecutive_same_ocr >= 4:
                        print(f"   ❌ Captcha permanently stalled on current proxy. Aborting login.")
                        break
                else:
                    last_ocr_code = code
                    consecutive_same_ocr = 0

                # Ensure password was not cleared by checkotprequire()
                try:
                    if not pwd_box.get_attribute("value"):
                        driver.execute_script("arguments[0].removeAttribute('readonly')", pwd_box)
                        pwd_box.send_keys(password)
                except Exception:
                    pass

                captcha_box = driver.find_element(By.ID, "LoginForm_verifyCode")
                captcha_box.clear()
                captcha_box.send_keys(code)
                print(f"   - Attempt {attempt+1}/{max_retries}: Trying OCR code: '{code}'")
            else:
                print(f"   - Attempt {attempt+1}/{max_retries}: OCR failed to read code. Retrying...")
                continue
                
            submit_btns = driver.find_elements(By.ID, "submitbuttonwelcome")
            if not submit_btns:
                submit_btns = driver.find_elements(By.XPATH, "//button[@id='submitbutton' or contains(text(),'Login')]")
            if submit_btns:
                try:
                    submit_btns[0].click()
                except Exception:
                    driver.execute_script("arguments[0].click();", submit_btns[0])

            # Portal performs 2 sequential POSTs (AJAX validation -> hidden form submit redirect).
            # Poll up to 15s for either authenticated session or visible validation error.
            err_txt = ""
            for _ in range(30):
                time.sleep(0.5)
                if is_logged_in(driver):
                    login_success = True
                    break
                try:
                    err_elems = driver.find_elements(
                        By.CSS_SELECTOR,
                        "#LoginForm_verifyCode_em_, #password_error, #LoginForm_username_em_, #LoginForm_password_em_, .errorMessage, .alert-danger"
                    )
                    visible_errs = [e.text.strip() for e in err_elems if e.is_displayed() and e.text.strip()]
                    if visible_errs:
                        err_txt = " | ".join(visible_errs)
                        break
                except Exception:
                    pass
            
            if login_success or is_logged_in(driver):
                # Allow post-login dashboard redirect to finish releasing the server-side PHP session lock
                for _ in range(10):
                    try:
                        if driver.execute_script("return document.readyState") in ("interactive", "complete"):
                            break
                    except Exception:
                        pass
                    time.sleep(0.5)
                time.sleep(2)
                print(f"✅ Login successful for {username}!")
                login_success = True
                break
            else:
                if not err_txt:
                    err_elems = driver.find_elements(By.CSS_SELECTOR, ".errorMessage, .alert-danger, #LoginForm_verifyCode_em_, #password_error")
                    err_txt = " | ".join([e.text.strip() for e in err_elems if e.text.strip()])
                print(f"⚠️ Login attempt {attempt + 1} did not succeed. (Title: {driver.title}, Msg: {err_txt or 'Invalid captcha/credentials'})")
        except Exception as e:
            short_err = str(e).splitlines()[0] if str(e) else str(e)
            print(f"⚠️ Error during login attempt {attempt + 1}: {short_err} (Current URL: {driver.current_url})")
            err_upper = str(e).upper()
            if any(tok in err_upper for tok in ("ERR_", "CHROME ERROR PAGE", "TIMED OUT", "TIMEOUT", "PROXY", "SOCKS", "CONNECTION_RESET", "CONNECTION_REFUSED", "CONNECTION_CLOSED", "EMPTY_RESPONSE")):
                print("🔌 Network/Proxy failure detected during login — aborting current proxy immediately to rotate.")
                break

    if not login_success:
        try:
            os.makedirs("debug_screenshots", exist_ok=True)
            screenshot_path = f"debug_screenshots/login_failed_{username}_{int(time.time())}.png"
            driver.save_screenshot(screenshot_path)
            print(f"📸 Saved failure screenshot: {screenshot_path}")
        except Exception:
            pass

    return login_success

def manual_login_fallback(driver, username, password):
    """
    Handles login with manual fallback if OCR fails or is not used.
    """
    pass # Logic will be in the main scripts for flow control

_FAILED_PROXIES = set()

def ensure_active_proxy(force_refresh=False):
    """
    Verifies that the configured Indian proxy is alive and responsive to the Assam Excise portal.
    Respects static Oracle Cloud SSH tunnels (STATIC_INDIAN_PROXY=true).
    Otherwise rotates through INDIAN_PROXY_POOL / .active_proxy_pool before falling back to a fresh scan.
    """
    if os.environ.get("STATIC_INDIAN_PROXY") == "true" and os.environ.get("INDIAN_PROXY"):
        return os.environ.get("INDIAN_PROXY")

    if os.environ.get("USE_INDIAN_PROXY") == "true":
        try:
            import find_indian_proxy
        except ImportError:
            import sys
            sys.path.append(os.path.dirname(os.path.abspath(__file__)))
            import find_indian_proxy

        current_proxy = os.environ.get("INDIAN_PROXY")
        if force_refresh and current_proxy:
            _FAILED_PROXIES.add(current_proxy)

        if current_proxy and not force_refresh and current_proxy not in _FAILED_PROXIES:
            try:
                res = find_indian_proxy.verify_single_proxy(current_proxy)
                if res:
                    print(f"   🎯 Indian proxy is healthy ({current_proxy}, latency: {res[1]:.2f}s)")
                    return current_proxy
            except Exception:
                pass
            print(f"   ⚠️ Current Indian proxy ({current_proxy}) is unresponsive or timed out.")
            _FAILED_PROXIES.add(current_proxy)

        # 1. Try instant failover from INDIAN_PROXY_POOL env var + .active_proxy_pool file
        pool_proxies = []
        env_pool = os.environ.get("INDIAN_PROXY_POOL", "")
        if env_pool:
            pool_proxies.extend([p.strip() for p in env_pool.split(",") if p.strip()])
        pool_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".active_proxy_pool")
        if os.path.exists(pool_file):
            try:
                with open(pool_file, "r") as pf:
                    for line in pf:
                        p = line.strip()
                        if p and p not in pool_proxies:
                            pool_proxies.append(p)
            except Exception as e_pool:
                print(f"   ⚠️ Pool file read warning: {e_pool}")

        for cand in pool_proxies:
            if cand in _FAILED_PROXIES:
                continue
            res = find_indian_proxy.verify_single_proxy(cand)
            if res:
                os.environ["INDIAN_PROXY"] = cand
                try:
                    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".active_proxy"), "w") as af:
                        af.write(cand)
                except Exception:
                    pass
                print(f"   🏆 Instant failover to pool Indian proxy: {cand} (latency: {res[1]:.2f}s)")
                return cand
            else:
                _FAILED_PROXIES.add(cand)

        # 2. Fallback: fresh 2-stage scan excluding already-failed proxies
        print("   🔄 Discovering fresh live Indian proxy pool...")
        try:
            new_proxy = find_indian_proxy.find_working_indian_proxy(
                max_candidates=250,
                max_workers=40,
                exclude=_FAILED_PROXIES
            )
            if new_proxy:
                os.environ["INDIAN_PROXY"] = new_proxy
                print(f"   🏆 Rotated to fresh Indian proxy: {new_proxy}")
                return new_proxy
        except Exception as e_find:
            print(f"   ⚠️ Proxy rotation error: {e_find}")
            
    return os.environ.get("INDIAN_PROXY")

def set_date_input(driver, wait, elem_id, target_date):
    """Sets date input field directly via JS and falls back to UI datepicker if needed."""
    date_str_fmt1 = target_date.strftime("%d-%b-%Y")
    
    set_success = False
    try:
        elem = driver.find_element(By.ID, elem_id)
        driver.execute_script("arguments[0].removeAttribute('readonly')", elem)
        driver.execute_script("arguments[0].value = arguments[1];", elem, date_str_fmt1)
        driver.execute_script("arguments[0].dispatchEvent(new Event('input', { bubbles: true }));", elem)
        driver.execute_script("arguments[0].dispatchEvent(new Event('change', { bubbles: true }));", elem)
        driver.execute_script("arguments[0].dispatchEvent(new Event('blur', { bubbles: true }));", elem)
        driver.execute_script("""
            try {
                if (window.jQuery) {
                    var $el = jQuery(arguments[0]);
                    $el.datepicker('update', arguments[1]);
                    $el.trigger('changeDate');
                }
            } catch(e) {}
        """, elem, date_str_fmt1)
        time.sleep(0.3)
        val = elem.get_attribute("value")
        if val and (date_str_fmt1 in val or target_date.strftime("%d") in val):
            set_success = True
    except Exception as e:
        print(f"   ⚠️ Direct date setting on #{elem_id} failed: {e}")
        
    if not set_success:
        try:
            elem = wait.until(EC.element_to_be_clickable((By.ID, elem_id)))
            driver.execute_script("arguments[0].click();", elem)
            time.sleep(0.5)
            select_date_ui(driver, wait, target_date)
        except Exception as e_ui:
            print(f"   ⚠️ UI datepicker selection on #{elem_id} failed: {e_ui}")

def select_date_ui(driver, wait, target_date):
    """Automates datepicker selection on calendar UI."""
    day_to_select = str(int(target_date.strftime('%d')))
    try:
        current_calendar_month_year = driver.find_element(By.CSS_SELECTOR, "div.datepicker-days .datepicker-switch").text
    except Exception as e:
        print("   ⚠️ Error reading datepicker view:", e)
        return

    target_month_year = target_date.strftime('%B %Y')
    while target_month_year != current_calendar_month_year:
        curr_dt_obj = datetime.strptime(current_calendar_month_year, '%B %Y')
        if target_date.year < curr_dt_obj.year or (target_date.year == curr_dt_obj.year and target_date.month < curr_dt_obj.month):
             driver.find_element(By.CSS_SELECTOR, "div.datepicker-days .prev").click()
        else:
             driver.find_element(By.CSS_SELECTOR, "div.datepicker-days .next").click()
        time.sleep(0.5)
        current_calendar_month_year = driver.find_element(By.CSS_SELECTOR, "div.datepicker-days .datepicker-switch").text

    day_element_xpath = f"//div[contains(@class,'datepicker-days')]//td[not(contains(@class, 'old')) and not(contains(@class, 'new')) and text()='{day_to_select}']"
    wait.until(EC.element_to_be_clickable((By.XPATH, day_element_xpath))).click()

def send_telegram_message(message, bot_token, chat_id):
    """
    Sends a message via Telegram Bot API.
    Supports single or multiple comma-separated Chat IDs.
    Automatically splits long messages that exceed Telegram's 4096 character limit.
    
    Args:
        message (str): The text message to send.
        bot_token (str): The API token for the bot (from @BotFather).
        chat_id (str): The Chat ID(s) to send the message to. Can be comma-separated.
    
    Returns:
        bool: True if successful for ALL recipients, False if ANY fail.
    """
    if not bot_token or not chat_id:
        print("⚠️ Telegram configuration missing (Bot Token or Chat ID). Skipping message send.")
        return False

    # Handle multiple Chat IDs
    chat_ids = [cid.strip() for cid in str(chat_id).split(',') if cid.strip()]
    
    # Split message into chunks (max 4000 chars to safely be under the 4096 limit)
    chunks = []
    current_chunk = ""
    for line in message.split('\n'):
        if len(current_chunk) + len(line) + 1 > 4000:
            if current_chunk:
                chunks.append(current_chunk)
                current_chunk = line
            else:
                # very long single line fallback
                while len(line) > 4000:
                    chunks.append(line[:4000])
                    line = line[4000:]
                current_chunk = line
        else:
            if current_chunk:
                current_chunk += '\n' + line
            else:
                current_chunk = line
    if current_chunk:
        chunks.append(current_chunk)

    overall_success = True
    
    for cid in chat_ids:
        print(f"📱 Sending Telegram message to Chat ID {cid} (in {len(chunks)} parts)...")
        
        for idx, chunk in enumerate(chunks, 1):
            try:
                # Use POST request for better handling of long text and special characters
                url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
                payload = {
                    "chat_id": cid,
                    "text": chunk,
                    "parse_mode": "Markdown"
                }
                
                response = requests.post(url, json=payload, timeout=20)
                
                if response.status_code == 200:
                    if len(chunks) > 1:
                        print(f"✅ Telegram message (part {idx}/{len(chunks)}) sent successfully to {cid}!")
                    else:
                        print(f"✅ Telegram message sent successfully to {cid}!")
                else:
                    print(f"❌ Telegram API Failed for {cid}: Status {response.status_code}, Response: {response.text}")
                    overall_success = False
                    
                # Small delay between chunks to avoid rate limiting
                if len(chunks) > 1 and idx < len(chunks):
                    import time
                    time.sleep(1)
                    
            except Exception as e:
                print(f"❌ Error sending Telegram message to {cid}: {e}")
                overall_success = False
            
    return overall_success

def save_cookies(driver, filepath):
    """
    Saves the current session cookies to a JSON file.
    """
    try:
        cookies = driver.get_cookies()
        with open(filepath, 'w') as f:
            json.dump(cookies, f, indent=4)
        print(f"🍪 Cookies saved to {filepath}")
    except Exception as e:
        print(f"⚠️ Failed to save cookies: {e}")

def load_cookies(driver, filepath, domain):
    """
    Loads cookies from a JSON file and adds them to the driver.
    Requires the driver to be on the correct domain (page loaded) first.
    """
    if not os.path.exists(filepath):
        return False
        
    try:
        with open(filepath, 'r') as f:
            cookies = json.load(f)
            
        # Add cookies
        for cookie in cookies:
            try:
                # Selenium requires strict domain matching or no domain for localhost/IP
                # We can strip domain to be safe or trust the cookie file
                if 'expiry' in cookie:
                    del cookie['expiry'] # Avoid expiry issues? Or keep it? keeping it is better usually.
                
                # Check domain match if strictly enforced? For now, we trust.
                driver.add_cookie(cookie)
            except Exception as e:
                # Some cookies might fail (e.g. wrong domain), just skip
                pass
        
        print(f"🍪 Cookies loaded from {filepath}")
        return True
    except Exception as e:
        print(f"⚠️ Failed to load cookies: {e}")
        return False

def generate_whatsapp_reports(data_rows, incoming_checkpoint, report_header, combined_info_map=None):
    """
    Generates a list of formatted WhatsApp report strings with detailed liquor bifurcation (one per truck).
    Args:
        data_rows: List of rows [Date, Supplier, Truck, LiquorTypesStr, Quantity, ...]
        incoming_checkpoint: Dict { Date: { Truck: { LiquorName: { SizeSuffix: Qty } } } }
        report_header: Full header string (e.g. "Liqour Endorsements - 18 Oct")
        combined_info_map: Optional dict { Truck: { "previous_qty": int, "total_qty": int, "diff_qty": int } }
    Returns:
        List of strings containing the reports.
    """
    if not data_rows:
        return []

    # Mapping for display in report
    # Maps the stored suffix (from SIZE_SUFFIX_MAPPING) to User Preferred Display
    REPORT_SIZE_MAPPING = {
        "Can": "Can (AP)",
        "Bottle": "Bottle (BS)",
        "375ml": "Half (PP)",
        "750ml": "Full (QQ)",
        "180ml": "Quarter (NN)",
        "Full": "Full (JM/QM/JQ)",
        "Quarter": "Quarter (CP/CR/CQ/NQ)",
        "Half": "Half (PQ)",
        "Pint": "Pint (UP/ZA)",
        "Stubby": "Stubby (GP)",
        "Keg": "Keg (TT)",
        "CA": "CA",
        "CS": "CS",
    }
    
    # Also handle the raw codes if they linger (just in case)
    RAW_CODE_MAPPING = {
        "AP": "Can (AP)",
        "BS": "Bottle (BS)",
        "PP": "Half (PP)",
        "QQ": "Full (QQ)",
        "NN": "Quarter (NN)",
        "JM": "Full (JM/QM)",
        "QM": "Full (JM/QM)",
        "JQ": "Full (JQ)",
        "PQ": "Half (PQ)",
        "NQ": "Quarter (NQ)",
        "SA": "Bottle (SA)",
        "ZA": "Pint (ZA)",
        "CA": "CA",
        "CS": "CS",
        "CP": "Quarter (CP/CR/CQ)",
        "CR": "Quarter (CP/CR/CQ)",
        "CQ": "Quarter (CP/CR/CQ)",
        "UP": "Pint (UP)",
        "GP": "Stubby (GP)",
        "TT": "Keg (TT)",
    }
    
    # Helper to clean text for markdown
    def clean_md(t):
        if not t: return ""
        # Replace backticks with single quotes to prevent markdown code block errors
        # Replace &amp; with &
        return str(t).replace("`", "'").replace("&amp;", "&")

    # Helper for date normalization
    from datetime import datetime
    def norm(d):
        if not d: return ""
        try: 
            return datetime.strptime(d, '%d-%b-%Y').strftime('%Y-%m-%d')
        except: 
            try: return datetime.strptime(d, '%Y-%m-%d').strftime('%Y-%m-%d')
            except: 
                # Try simple strip
                return d.strip()

    # Helper to clean/shorten/resolve the supplier name
    def get_clean_short_supplier(supplier):
        if not supplier:
            return ""
        import re
        
        # 1. Strip parentheses/volume details
        clean_val = re.sub(r'\(.*?\)', '', supplier).strip()
        clean_val = " ".join(clean_val.split())
        
        # Brand-to-Supplier Mapping
        BRAND_TO_SUPPLIER_MAPPING = {
            "He Man 9000": "Rhino",
            "He Man 9000 Bottle": "Rhino",
            "Budweiser": "Anheuser Busch",
            "Budweiser Magnum": "Anheuser Busch",
            "Corona": "Anheuser Busch",
            "Hoegaarden": "Anheuser Busch",
            "Hoegaarden Witbier": "Anheuser Busch",
            "Tuborg": "Carlsberg",
            "Carlsberg": "Carlsberg",
            "Kingfisher": "Sunit",
            "Kingfisher Lager": "Sunit",
            "Kingfisher Original Strong": "Sunit",
            "Kingfisher Strong": "Sunit",
            "Royal Stag": "Pernod Ricard",
            "Blenders Pride": "Pernod Ricard",
            "Imperial Blue": "Pernod Ricard",
            "100 Pipers": "Pernod Ricard",
            "McDowell's": "United Spirits",
            "Celebration Rum": "United Spirits",
            "Signature": "United Spirits",
            "Royal Challenge": "United Spirits",
            "Old Monk": "Mohan Meakin",
            "Sterling Reserve": "Allied Blenders",
            # Country Spirit Brands -> Suppliers
            "Masti": "Pragati",
            "Masti Special": "Pragati",
            "Masti No. 1": "Pragati",
            "Rhino Tango": "Rhino",
            "Rhino No 1": "Rhino",
            "Rhino Whiskey": "Rhino",
        }
        
        # Check if clean_val matches a brand name to resolve to its supplier
        for brand, sup in BRAND_TO_SUPPLIER_MAPPING.items():
            if brand.lower() in clean_val.lower():
                return sup
                
        # 2. Try standard get_short_supplier_name if imported/available
        try:
            from liquor_data import get_short_supplier_name
            short_name = get_short_supplier_name(supplier)
            if short_name and short_name != supplier:
                return short_name
        except Exception:
            pass
            
        # 3. Clean up the unmapped name by stripping common suffixes (avoiding '...')
        cleaned = clean_val
        suffixes = [
            r'\bPVT\.?\s*LTD\.?\b',
            r'\bLTD\.?\b',
            r'\bPVT\.?\b',
            r'\bLLP\b',
            r'\bPRIVATE\b',
            r'\bLIMITED\b',
            r'\bINDIA\b',
            r'\bCO\.?\b',
            r'\bCOMPANY\b',
            r'\bDISTILLERY\b',
            r'\bDISTILLERIES\b',
            r'\bBREWERIES\b',
            r'\bBREWERY\b',
            r'\bMANUFACTURERS\b',
            r'\bINDUSTRIES\b',
        ]
        for pattern in suffixes:
            cleaned = re.sub(pattern, '', cleaned, flags=re.IGNORECASE).strip()
        
        cleaned = " ".join(cleaned.split()).rstrip(",- ").strip()
        return cleaned

    reports = []

    for idx, row in enumerate(data_rows, 1):
        # row structure: [Date, Supplier, Truck, LiquorTypes, Quantity, Status, DateArrived, DateCompleted, TelegramSupplier (Optional)]
        date_raw = row[0]
        truck_val = clean_md(row[2])
        qty_val = row[4]
        
        # Try to find detailed data in checkpoint
        detailed_data = None
        
        # 1. Direct lookup
        if date_raw in incoming_checkpoint and truck_val in incoming_checkpoint[date_raw]:
             detailed_data = incoming_checkpoint[date_raw][truck_val]
        else:
             # 2. Normalized Date Search
             target_norm = norm(date_raw)
             for cp_date in incoming_checkpoint:
                 if norm(cp_date) == target_norm:
                     if truck_val in incoming_checkpoint[cp_date]:
                         detailed_data = incoming_checkpoint[cp_date][truck_val]
                         break
                         
        # Determine Supplier Display Name
        # Row layouts supported:
        #   - 12 elements (v2 with PermitNumber[9], PassNumber[10], TelegramSupplier[11])
        #   - 10 elements (legacy with Bifurcation[8], TelegramSupplier[9])
        #   - 9 elements (oldest legacy with TelegramSupplier[8])
        telegram_supplier = None
        if len(row) >= 12:
            telegram_supplier = row[11]
        elif len(row) > 9:
            telegram_supplier = row[9]
        elif len(row) == 9:
            telegram_supplier = row[8]
        
        if not telegram_supplier and detailed_data and "_TelegramSupplier" in detailed_data:
            telegram_supplier = detailed_data["_TelegramSupplier"]
            
        supplier_val = clean_md(telegram_supplier if telegram_supplier else row[1])
        
        # Layout requirements for mobile:
        # Supplier name, then immediately Truck Number, Cases, slight spacing, then Details.
        
        # Clean and shorten the supplier name for the header, keep full mapped name for the body
        short_supplier = get_clean_short_supplier(supplier_val)
        
        # Check for combined endorsement info
        clean_t = "".join(str(truck_val).split()).upper()
        combined_info = None
        if combined_info_map:
            target_norm = norm(date_raw)
            combined_info = (
                combined_info_map.get(clean_t) or 
                combined_info_map.get(f"{target_norm}|{clean_t}") or
                combined_info_map.get(f"{date_raw}|{clean_t}") or
                combined_info_map.get(truck_val)
            )

        line = f"📅 *Date:* {clean_md(date_raw)}\n"
        if supplier_val:
            line += f"🏢 *Supplier:* {supplier_val}\n"
        line += f"🚛 *Truck:* `{truck_val}`\n"
        
        if combined_info:
            prev_cases = combined_info.get("previous_qty", 0)
            tot_cases = combined_info.get("total_qty", qty_val)
            line += f"📦 *Added Cases:* {qty_val}\n"
            line += f"🔗 *Combined Truck:* Added to previous {prev_cases} cases truck (Total: {tot_cases} cases)\n"
        else:
            line += f"📦 *Total Cases:* {qty_val}\n"
        
        if detailed_data:
            # User requested 1 consistent order. Alphabetical sort on liquor names prevents random jumping.
            sorted_liquors = sorted([item for item in detailed_data.items() if item[0] != '_TelegramSupplier'], key=lambda x: x[0])
            
            details_header = f"\nDetails ({qty_val} Cases):\n" if combined_info else "\nDetails:\n"
            line += details_header
            
            detail_lines = []
            for liquor_name, size_dict in sorted_liquors:
                # Sort sizes in standard excise order: Full -> Half -> Quarter
                size_priority = {
                    "Full": 1, "QQ": 1, "JM": 1, "QM": 1, "750ml": 1, "JQ": 1, "700ml": 1,
                    "Half": 2, "PP": 2, "375ml": 2, "PQ": 2, "350ml": 2,
                    "Quarter": 3, "NN": 3, "CP": 3, "CR": 3, "CQ": 3, "180ml": 3, "NQ": 3, "187ml": 3,
                    "CA": 1,
                    "CS": 2,
                    "Pint": 4, "UP": 4, "ZA": 4, "330ml": 4,
                    "Stubby": 5, "GP": 5,
                    "Bottle": 6, "BS": 6, "SA": 6, "360ml": 6,
                    "Can": 7, "AP": 7,
                    "Keg": 8, "TT": 8
                }
                
                parts = []
                for suffix, q in sorted(size_dict.items(), key=lambda x: size_priority.get(x[0], 99)):
                    # Map suffix to display format
                    display_suffix = REPORT_SIZE_MAPPING.get(suffix, suffix)
                    # If suffix matches raw code, map it too
                    if suffix in RAW_CODE_MAPPING:
                        display_suffix = RAW_CODE_MAPPING[suffix]
                        
                    parts.append(f"{display_suffix}: {q}")
                
                parts_str = ", ".join(parts)
                # Bullet point brand, indent sizes below it
                detail_lines.append(f"• *{clean_md(liquor_name)}*\n  ↳ {parts_str}")
                
            line += "\n".join(detail_lines)
        else:
            # Fallback to old string if detailed data missing
            liquor_val = row[3]
            details_header = f"\nDetails ({qty_val} Cases):\n" if combined_info else "\nDetails:\n"
            line += f"{details_header}• *{liquor_val}*"
            
        # Check if we are doing a Country Spirit endorsement
        is_cs = report_header and ("Country Spirit" in report_header or "CS" in report_header)
        prefix = "CS: " if is_cs else ""

        # Gather unique brand names from detailed checkpoint data or row types
        brands_list = []
        if detailed_data:
            brands_list = sorted([k for k in detailed_data.keys() if k != '_TelegramSupplier'])
        else:
            raw_types = row[3] if len(row) > 3 else ""
            if raw_types:
                brands_list = [b.strip() for b in raw_types.split(',') if b.strip()]

        cleaned_brands = []
        for b in brands_list:
            cb = b
            for suffix in ["Bottle", "Can", "Pint", "Half", "Quarter", "Stubby", "Keg"]:
                if cb.endswith(" " + suffix):
                    cb = cb[:-len(suffix)-1].strip()
                elif cb.endswith(suffix):
                    cb = cb[:-len(suffix)].strip()
            cleaned_brands.append(cb)

        seen_b = set()
        uniq_b = []
        for cb in cleaned_brands:
            if cb not in seen_b:
                seen_b.add(cb)
                # Omit brand name if it's already redundant with supplier name or 'CS'
                if cb.lower() not in short_supplier.lower() and short_supplier.lower() not in cb.lower():
                    uniq_b.append(cb)

        # Apply a length budget for brand listing to prevent shabbiness
        brands_part = ""
        if uniq_b:
            char_budget = 35
            current_brands = []
            current_len = 0
            for brand in uniq_b:
                brand_len = len(brand)
                added_len = brand_len + (2 if current_brands else 0)
                if current_len + added_len <= char_budget:
                    current_brands.append(brand)
                    current_len += added_len
                else:
                    current_brands.append("...")
                    break
            
            if current_brands:
                if current_brands[-1] == "...":
                    brands_part = ", ".join(current_brands[:-1]) + ", ..."
                else:
                    brands_part = ", ".join(current_brands)

        # Build dynamic title info
        display_header = report_header
        if short_supplier or qty_val is not None:
            parts = []
            if short_supplier:
                parts.append(f"{prefix}{short_supplier}")
            if qty_val is not None:
                if combined_info:
                    parts.append(f"({qty_val} Cases - Combined)")
                else:
                    parts.append(f"({qty_val} Cases)")
            
            display_header = " ".join(parts)
            if brands_part:
                display_header += f" - {brands_part}"

        final_text = []
        if display_header:
            final_text.append(f"🥃 *{clean_md(display_header)}*")
        else:
            final_text.append("═══ ❖ ═══")
            
        final_text.append(line)
        final_text.append("═══ ❖ ═══")
        
        reports.append("\n\n".join(final_text))
        
    return reports


def get_bifurcation_string(date_raw, truck_val, incoming_checkpoint):
    """
    Returns a structured single-line string breakdown of liquor quantities from the checkpoint data.
    E.g. "Kingfisher (Can: 1400); Royal Stag (Full: 120, Half: 100)"
    """
    if not incoming_checkpoint:
        return ""

    # Mapping for display in report
    REPORT_SIZE_MAPPING = {
        "Can": "Can",
        "Bottle": "Bottle",
        "375ml": "Half",
        "750ml": "Full",
        "180ml": "Quarter",
        "Full": "Full",
        "Quarter": "Quarter",
        "Half": "Half",
        "Pint": "Pint",
        "Stubby": "Stubby",
        "Keg": "Keg",
        "CA": "CA",
        "CS": "CS",
    }
    RAW_CODE_MAPPING = {
        "AP": "Can",
        "BS": "Bottle",
        "PP": "Half",
        "QQ": "Full",
        "NN": "Quarter",
        "JM": "Full",
        "QM": "Full",
        "JQ": "Full",
        "PQ": "Half",
        "NQ": "Quarter",
        "SA": "Bottle",
        "ZA": "Pint",
        "CA": "CA",
        "CS": "CS",
        "CP": "Quarter",
        "CR": "Quarter",
        "CQ": "Quarter",
        "UP": "Pint",
        "GP": "Stubby",
        "TT": "Keg",
    }

    # Helper for date normalization
    from datetime import datetime
    def norm(d):
        if not d: return ""
        try: 
            return datetime.strptime(d, '%d-%b-%Y').strftime('%Y-%m-%d')
        except: 
            try: return datetime.strptime(d, '%Y-%m-%d').strftime('%Y-%m-%d')
            except: return d.strip()

    # Try to find detailed data in checkpoint
    detailed_data = None
    if date_raw in incoming_checkpoint and truck_val in incoming_checkpoint[date_raw]:
         detailed_data = incoming_checkpoint[date_raw][truck_val]
    else:
         target_norm = norm(date_raw)
         for cp_date in incoming_checkpoint:
             if norm(cp_date) == target_norm:
                 if truck_val in incoming_checkpoint[cp_date]:
                     detailed_data = incoming_checkpoint[cp_date][truck_val]
                     break

    if not detailed_data:
        return ""

    sorted_liquors = sorted([item for item in detailed_data.items() if item[0] != '_TelegramSupplier'], key=lambda x: x[0])
    
    from liquor_data import get_short_name

    parts_list = []
    for liquor_name, size_dict in sorted_liquors:
        mapped_name = get_short_name(liquor_name)
        # Sort sizes in standard excise order: Full -> Half -> Quarter
        size_priority = {
            "Full": 1, "QQ": 1, "JM": 1, "QM": 1, "750ml": 1, "JQ": 1, "700ml": 1,
            "Half": 2, "PP": 2, "375ml": 2, "PQ": 2, "350ml": 2,
            "Quarter": 3, "NN": 3, "CP": 3, "CR": 3, "CQ": 3, "180ml": 3, "NQ": 3, "187ml": 3,
            "CA": 1,
            "CS": 2,
            "Pint": 4, "UP": 4, "ZA": 4, "330ml": 4,
            "Stubby": 5, "GP": 5,
            "Bottle": 6, "BS": 6, "SA": 6, "360ml": 6,
            "Can": 7, "AP": 7,
            "Keg": 8, "TT": 8
        }
        
        size_parts = []
        for suffix, q in sorted(size_dict.items(), key=lambda x: size_priority.get(x[0], 99)):
            display_suffix = REPORT_SIZE_MAPPING.get(suffix, suffix)
            if suffix in RAW_CODE_MAPPING:
                display_suffix = RAW_CODE_MAPPING[suffix]
            size_parts.append(f"{display_suffix}: {q}")
        
        size_str = ", ".join(size_parts)
        parts_list.append(f"{mapped_name} ({size_str})")
        
    return "; ".join(parts_list)


def subtract_checkpoint_details(new_details, old_details):
    """
    Subtracts the old checkpoint details from the new checkpoint details
    to isolate only the new items and quantities for the second permit.
    """
    diff_details = {}
    if not new_details:
        return diff_details

    for liquor, sizes in new_details.items():
        if liquor == "_TelegramSupplier":
            continue
        old_sizes = old_details.get(liquor, {})
        diff_sizes = {}
        for size, qty in sizes.items():
            old_qty = old_sizes.get(size, 0)
            diff_qty = qty - old_qty
            if diff_qty > 0:
                diff_sizes[size] = diff_qty
        if diff_sizes:
            diff_details[liquor] = diff_sizes

    if "_TelegramSupplier" in new_details:
        diff_details["_TelegramSupplier"] = new_details["_TelegramSupplier"]
    elif "_TelegramSupplier" in old_details:
        diff_details["_TelegramSupplier"] = old_details["_TelegramSupplier"]

    return diff_details


def get_checkpoint_details(checkpoint, date_raw, truck_val):
    """
    Safely retrieves detailed information from the checkpoint for a given date
    and truck, checking for both direct raw-date match and normalized date match.
    """
    if not checkpoint:
        return {}
    if date_raw in checkpoint and truck_val in checkpoint[date_raw]:
        return checkpoint[date_raw][truck_val]
    
    from datetime import datetime
    def norm(d):
        if not d: return ""
        try: 
            return datetime.strptime(d, '%d-%b-%Y').strftime('%Y-%m-%d')
        except: 
            try: return datetime.strptime(d, '%Y-%m-%d').strftime('%Y-%m-%d')
            except: return d.strip()
            
    target_norm = norm(date_raw)
    for cp_date in checkpoint:
        if norm(cp_date) == target_norm:
            if truck_val in checkpoint[cp_date]:
                return checkpoint[cp_date][truck_val]
    return {}


def is_plate_typo(plate1, plate2):
    """
    Returns True if plate1 and plate2 are likely a typo of each other.
    Plates usually have format like AS03CC8606 vs AS03CC3606.
    Length difference <= 1, and character differences <= 1 (or common OCR/keypad confusion).
    Guaranteed not to raise an exception.
    """
    try:
        if not plate1 or not plate2:
            return False
        p1 = "".join(str(plate1).split()).upper()
        p2 = "".join(str(plate2).split()).upper()
        if p1 == p2:
            return True
        # Commercial plates are at least 6 characters (e.g. AS01A1234)
        if len(p1) < 6 or len(p2) < 6:
            return False
        if abs(len(p1) - len(p2)) > 1:
            return False
            
        # Same length check
        if len(p1) == len(p2):
            diffs = sum(1 for a, b in zip(p1, p2) if a != b)
            if diffs == 1:
                return True
            # Check common confusion pairs: (3, 8), (0, O), (1, I), (5, S), (8, B)
            confusion_pairs = {
                ('3', '8'), ('8', '3'), 
                ('0', 'O'), ('O', '0'), 
                ('1', 'I'), ('I', '1'), 
                ('5', 'S'), ('S', '5'), 
                ('8', 'B'), ('B', '8')
            }
            if diffs <= 2 and all((a, b) in confusion_pairs for a, b in zip(p1, p2) if a != b):
                return True
            return False
            
        # Single character insertion or deletion
        if len(p1) < len(p2):
            p1, p2 = p2, p1
        for i in range(len(p1)):
            if p1[:i] + p1[i+1:] == p2:
                return True
        return False
    except Exception:
        return False


def sanitize_excise_doc_number(val):
    """
    Cleans a scraped Permit Number or Pass Number string.
    Rejects empty values, placeholders ('-', 'N/A'), and date strings so
    a date column can never pollute PermitNumber / PassNumber.
    """
    if val is None:
        return ""
    s = " ".join(str(val).replace("\r", " ").replace("\n", " ").split()).strip()
    s = re.sub(r"\s*/\s*", "/", s)
    if not s or s.upper() in {"-", "--", "N/A", "NA", "NIL", "NONE"}:
        return ""
    # Reject pure date strings (e.g. 11-Dec-2026, 11/12/2026, 2026-12-11)
    if re.fullmatch(r"\d{1,2}[-/][A-Za-z]{3}[-/]\d{2,4}", s):
        return ""
    if re.fullmatch(r"\d{1,2}[-/]\d{1,2}[-/]\d{2,4}", s):
        return ""
    if re.fullmatch(r"\d{4}[-/]\d{1,2}[-/]\d{1,2}", s):
        return ""
    return s


def merge_doc_numbers(*sources):
    """
    Combines one or more Permit/Pass number strings or iterables into a clean,
    deduplicated, order-preserving comma-separated string.
    """
    seen = set()
    ordered = []

    def _add_item(raw):
        cleaned = sanitize_excise_doc_number(raw)
        if not cleaned:
            return
        key = cleaned.upper()
        if key not in seen:
            seen.add(key)
            ordered.append(cleaned)

    for src in sources:
        if not src:
            continue
        if isinstance(src, str):
            for part in re.split(r"[,;\n]+", src):
                _add_item(part)
        else:
            for item in src:
                if isinstance(item, str):
                    for part in re.split(r"[,;\n]+", item):
                        _add_item(part)
                else:
                    _add_item(item)

    return ", ".join(ordered)


def detect_form1_doc_columns(header_rows, default_permit_idx=4, default_pass_idx=2):
    """
    Inspects expanded Form No. 1 header rows (list of lists of column labels)
    to locate the exact 0-based indices for Permit Number and Pass Number.
    Strictly ignores date columns (e.g. 'Pass Date', 'Permit Date') and
    numeric index rows (['1', '2', '3', ...]).
    Falls back safely to verified defaults (permit=4, pass=2) if headers are unavailable.
    """
    permit_idx = None
    pass_idx = None
    matched_labels = {}

    for row in (header_rows or []):
        if not row:
            continue
        # Skip Form No. 1 column number row ["1", "2", "3", ...]
        non_empty = [str(c).strip() for c in row if str(c).strip()]
        if non_empty and all(c.isdigit() for c in non_empty):
            continue

        for idx, raw_cell in enumerate(row):
            label = " ".join(str(raw_cell or "").lower().split())
            if not label:
                continue
            # Never match date columns or supplier/vehicle/product columns
            if "date" in label or "valid" in label or "qty" in label or "quantity" in label:
                continue

            if permit_idx is None and "permit" in label:
                permit_idx = idx
                matched_labels["permit"] = str(raw_cell).strip()
            elif pass_idx is None and "pass" in label and "permit" not in label:
                pass_idx = idx
                matched_labels["pass"] = str(raw_cell).strip()

    if permit_idx is None:
        permit_idx = default_permit_idx
        matched_labels["permit"] = f"default_col_{default_permit_idx}"
    if pass_idx is None:
        pass_idx = default_pass_idx
        matched_labels["pass"] = f"default_col_{default_pass_idx}"

    # Safety guard: ensure permit and pass never resolve to the same column
    if permit_idx == pass_idx:
        permit_idx, pass_idx = default_permit_idx, default_pass_idx

    return permit_idx, pass_idx, matched_labels


def extract_form1_doc_columns(driver, default_permit_idx=4, default_pass_idx=2):
    """
    Reads the Form No. 1 table headers directly from the live DOM (expanding colSpan/rowSpan)
    and returns (permit_col_idx, pass_col_idx).
    """
    try:
        js = """
        const rows = Array.from(document.querySelectorAll('thead tr'));
        if (!rows.length) {
            const firstTbodyTr = document.querySelector('tbody tr');
            if (firstTbodyTr && firstTbodyTr.querySelectorAll('th').length > 0) {
                rows.push(firstTbodyTr);
            }
        }
        const grid = [];
        rows.forEach((tr, rIdx) => {
            if (!grid[rIdx]) grid[rIdx] = [];
            let cIdx = 0;
            Array.from(tr.querySelectorAll('th, td')).forEach(cell => {
                while (grid[rIdx][cIdx] !== undefined) cIdx++;
                const txt = (cell.innerText || cell.textContent || '').trim();
                const cs = parseInt(cell.colSpan || 1, 10) || 1;
                const rs = parseInt(cell.rowSpan || 1, 10) || 1;
                for (let dr = 0; dr < rs; dr++) {
                    if (!grid[rIdx + dr]) grid[rIdx + dr] = [];
                    for (let dc = 0; dc < cs; dc++) {
                        grid[rIdx + dr][cIdx + dc] = txt;
                    }
                }
                cIdx += cs;
            });
        });
        return grid;
        """
        header_grid = driver.execute_script(js) or []
        permit_idx, pass_idx, labels = detect_form1_doc_columns(
            header_grid,
            default_permit_idx=default_permit_idx,
            default_pass_idx=default_pass_idx
        )
        print(f"📋 Form No. 1 columns -> PermitNumber: col {permit_idx} ({labels.get('permit')}), PassNumber: col {pass_idx} ({labels.get('pass')})")
        return permit_idx, pass_idx
    except Exception as e:
        print(f"⚠️ Form No. 1 header detection fallback ({e}) -> PermitNumber: col {default_permit_idx}, PassNumber: col {default_pass_idx}")
        return default_permit_idx, default_pass_idx


def sort_endorsements_sheet(sheet):
    """
    Sorts Truck Endorsements or Country Spirit Endorsements worksheet:
    1. Status (Col 6) DESCENDING (Z-A): Unloading -> Not Opened -> Not Arrived -> Completed
    2. DateArrived (Col 7) DESCENDING (Z-A): Newest arrivals first, incident notes above empty cells
    3. DateofEndorsement (Col 1) DESCENDING (Z-A): Newest endorsed trucks first
    Preserves header row (Row 1) and spans all populated columns (e.g. A2:K<rows>).
    """
    try:
        import gspread
        all_vals = sheet.get_all_values()
        num_rows = len(all_vals)
        if num_rows <= 2:
            return
        max_cols = max(9, max((len(r) for r in all_vals), default=9))
        end_col_letter = gspread.utils.rowcol_to_a1(1, max_cols).rstrip("0123456789")
        range_str = f"A2:{end_col_letter}{num_rows}"
        print(f"📊 Auto-sorting sheet '{sheet.title}' over range {range_str} (Status Z-A, DateArrived Z-A)...")
        sheet.sort((6, 'des'), (7, 'des'), (1, 'des'), range=range_str)
        print(f"✅ Successfully auto-sorted '{sheet.title}'.")
    except Exception as e:
        print(f"⚠️ Warning: Auto-sort on '{sheet.title}' failed safely: {e}")

def find_fuzzy_truck_match(date_val, supplier_name, clean_truck, existing_data, scraped_trucks_on_date=None, scraped_qty=None, scraped_liquor=None, scraped_bifurcation=None):
    """
    Looks for an existing truck entry that is either:
    1. A likely typo match (1-2 characters off, candidate disappeared from portal)
    2. A whole-truck plate replacement (same date, same supplier, same qty, same bifurcation/liquor, candidate plate disappeared from portal)
    Guaranteed not to crash or raise an exception.
    Returns: (matched_key, matched_entry) or (None, None)
    """
    try:
        if not existing_data:
            return None, None
            
        def norm_sup(name):
            if not name:
                return ""
            try:
                from liquor_data import get_short_supplier_name
                s = get_short_supplier_name(name).lower()
            except Exception:
                s = str(name).lower()
            for w in ["india", "pvt", "ltd", "private", "limited", "tie", "up", "with", "holder", "of"]:
                s = s.replace(w, "")
            return "".join(filter(str.isalnum, s))
            
        scraped_supplier_norm = norm_sup(supplier_name)
        scraped_trucks_set = scraped_trucks_on_date or set()
        
        candidates = []
        for k, entry in existing_data.items():
            if entry.get('date') != date_val:
                continue
                
            cand_truck = entry.get('truck', '')
            if not cand_truck:
                parts = k.split('|')
                if len(parts) == 2:
                    cand_truck = parts[1]
                    
            # If candidate truck is also currently scraped on this date,
            # it is a real separate truck currently on portal, NOT a replaced/corrected truck
            if cand_truck in scraped_trucks_set:
                continue
                
            cand_supplier_norm = norm_sup(entry.get('supplier', ''))
            # If supplier normalized doesn't match and neither is substring of another
            if cand_supplier_norm != scraped_supplier_norm:
                if not (scraped_supplier_norm and cand_supplier_norm and (scraped_supplier_norm in cand_supplier_norm or cand_supplier_norm in scraped_supplier_norm)):
                    continue
            
            # Check for Whole-Truck Plate Replacement (same qty and same cargo)
            cand_qty = None
            try:
                cand_qty = int(str(entry.get('quantity', 0)).replace(',', ''))
            except Exception:
                pass

            if scraped_qty is not None and cand_qty is not None and int(scraped_qty) == cand_qty:
                cand_bifurcation = str(entry.get('bifurcation', '')).strip().lower()
                scraped_bif_clean = str(scraped_bifurcation or '').strip().lower()
                cand_liquor = str(entry.get('liquor', '')).strip().lower()
                scraped_liq_clean = str(scraped_liquor or '').strip().lower()
                
                # If exact cargo match or exact bifurcation match
                if (scraped_bif_clean and cand_bifurcation and scraped_bif_clean == cand_bifurcation) or \
                   (scraped_liq_clean and cand_liquor and scraped_liq_clean == cand_liquor):
                    print(f"   🔄 Whole-truck plate replacement identified: {cand_truck} -> {clean_truck} ({cand_qty} Cases, {supplier_name})")
                    return k, entry

            # Quantity guard for typos: a combined or corrected endorsement will have >= quantity
            if scraped_qty is not None and cand_qty is not None and int(scraped_qty) < cand_qty:
                continue
                
            if is_plate_typo(clean_truck, cand_truck):
                dist = sum(1 for a, b in zip(clean_truck, cand_truck) if a != b) if len(clean_truck) == len(cand_truck) else 1
                candidates.append((dist, k, entry))
                
        if candidates:
            candidates.sort(key=lambda x: x[0])
            return candidates[0][1], candidates[0][2]
            
        return None, None
    except Exception:
        return None, None


