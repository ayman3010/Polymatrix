"""Service for scraping CME FedWatch Tool target rate probabilities.
CME FedWatch Tool - ULTRA AGGRESSIVE Scraper
Features: Proxy rotation, user agent rotation, cookie handling, rate limit bypassing
"""

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from bs4 import BeautifulSoup
from typing import Dict, List, Optional
from datetime import datetime, timedelta
import json
import re
import time
import random
import os
import urllib3

# Disable SSL warnings
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)


class FedWatchService:
    """Service to scrape and parse CME FedWatch Tool data using aggressive scraping techniques."""
    
    FEDWATCH_URL = "https://www.investing.com/central-banks/fed-rate-monitor"
    
    def __init__(self, proxies=None):
        """
        Initialize aggressive scraper
        
        Args:
            proxies: List of proxy servers ['http://proxy1:port', 'http://proxy2:port']
        """
        self.proxies = proxies or []
        self.current_proxy_idx = 0
        self.last_fetch = None
        self.cached_data = None
        
        self.user_agents = [
            'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
            'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
            'Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:121.0) Gecko/20100101 Firefox/121.0',
            'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.1 Safari/605.1.15',
            'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
        ]
        
        self.session = None
        self.setup_session()
    
    def setup_session(self):
        """Setup session with retry logic and connection pooling"""
        self.session = requests.Session()
        
        # Aggressive retry strategy
        retry_strategy = Retry(
            total=5,
            backoff_factor=1,
            status_forcelist=[429, 500, 502, 503, 504],
            allowed_methods=["HEAD", "GET", "OPTIONS", "POST"]
        )
        
        adapter = HTTPAdapter(max_retries=retry_strategy, pool_connections=10, pool_maxsize=20)
        self.session.mount("http://", adapter)
        self.session.mount("https://", adapter)
        
        # Disable SSL verification (DANGEROUS - only for testing)
        self.session.verify = False
    
    def get_random_headers(self):
        """Generate random but realistic headers"""
        user_agent = random.choice(self.user_agents)
        
        headers = {
            'User-Agent': user_agent,
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8',
            'Accept-Language': 'en-US,en;q=0.9',
            # Don't request br encoding - some servers have issues with it
            'Accept-Encoding': 'gzip, deflate',
            'DNT': '1',
            'Connection': 'keep-alive',
            'Upgrade-Insecure-Requests': '1',
            'Sec-Fetch-Dest': 'document',
            'Sec-Fetch-Mode': 'navigate',
            'Sec-Fetch-Site': 'none',
            'Sec-Fetch-User': '?1',
            'Cache-Control': 'max-age=0',
        }
        
        # Randomly add or remove some headers to appear more human
        if random.random() > 0.5:
            headers['Referer'] = 'https://www.google.com/'
        
        return headers
    
    def get_next_proxy(self):
        """Rotate to next proxy"""
        if not self.proxies:
            return None
        
        proxy = self.proxies[self.current_proxy_idx]
        self.current_proxy_idx = (self.current_proxy_idx + 1) % len(self.proxies)
        
        return {
            'http': proxy,
            'https': proxy
        }
    
    def fetch_with_retries(self, url, max_attempts=5):
        """
        Fetch URL with multiple retry strategies
        """
        for attempt in range(max_attempts):
            try:
                print(f"[FedWatch] Attempt {attempt + 1}/{max_attempts}")
                
                headers = self.get_random_headers()
                proxy = self.get_next_proxy()
                
                if proxy:
                    print(f"[FedWatch] Using proxy: {proxy['http']}")
                
                # Random delay between requests (3-8 seconds)
                if attempt > 0:
                    delay = random.uniform(3, 8)
                    print(f"[FedWatch] Waiting {delay:.1f}s before retry...")
                    time.sleep(delay)
                
                print(f"[FedWatch] Fetching: {url}")
                response = self.session.get(
                    url,
                    headers=headers,
                    proxies=proxy,
                    timeout=30,
                    allow_redirects=True
                )
                
                print(f"[FedWatch] Status: {response.status_code}")
                
                if response.status_code == 200:
                    return response
                elif response.status_code == 403:
                    print("[FedWatch] 403 Forbidden - Bot detection triggered")
                    # Try different approach
                    if attempt < max_attempts - 1:
                        print("[FedWatch] Switching strategy...")
                        time.sleep(5)
                        continue
                elif response.status_code == 429:
                    print("[FedWatch] 429 Too Many Requests - Rate limited")
                    wait_time = int(response.headers.get('Retry-After', 60))
                    print(f"[FedWatch] Waiting {wait_time}s as requested...")
                    time.sleep(wait_time)
                else:
                    print(f"[FedWatch] Unexpected status: {response.status_code}")
                
            except requests.exceptions.ProxyError:
                print(f"[FedWatch] Proxy error - rotating to next proxy")
                continue
            except requests.exceptions.Timeout:
                print(f"[FedWatch] Request timeout")
                continue
            except Exception as e:
                print(f"[FedWatch] Error: {str(e)}")
                continue
        
        return None
    
    def extract_data_from_html(self, html):
        """Extract FedWatch data from HTML and return in expected format"""
        try:
            soup = BeautifulSoup(html, 'html.parser')
            probabilities = []
            current_rate = None
            meeting_date = None
            
            # Strategy 1: Look for JSON in script tags (but filter out i18n/translation data)
            scripts = soup.find_all('script')
            for script in scripts:
                if script.string:
                    script_text = script.string
                    # Look for patterns that might contain FedWatch data (not translations)
                    # Skip if it looks like translation data
                    if any(keyword in script_text.lower() for keyword in ['fedwatch', 'probability', 'meeting', 'rate', 'target']):
                        # Skip translation/i18n data
                        if 'i18n' in script_text.lower() or 'translation' in script_text.lower() or 'window.i18nTranslations' in script_text:
                            continue
                        
                        # Try to extract JSON - look for more specific patterns
                        patterns = [
                            r'(?:fedwatch|fedWatch|FedWatch)[\s\S]*?=\s*(\{[\s\S]*?\});',
                            r'(?:probabilities|rates|data)\s*[:=]\s*(\[[\s\S]*?\]|\{[\s\S]*?\})',
                            r'var\s+\w*[Ff]ed\w*\s*=\s*(\{[\s\S]*?\});',
                            r'const\s+\w*[Ff]ed\w*\s*=\s*(\{[\s\S]*?\});',
                        ]
                        
                        for pattern in patterns:
                            matches = re.findall(pattern, script_text, re.IGNORECASE | re.DOTALL)
                            for match in matches:
                                try:
                                    # Clean up the JSON
                                    cleaned = match.strip()
                                    if cleaned.endswith(';'):
                                        cleaned = cleaned[:-1]
                                    
                                    data = json.loads(cleaned)
                                    if isinstance(data, dict) and len(data) > 0:
                                        # Filter out translation data (keys are usually strings that match values)
                                        keys = list(data.keys())[:5]
                                        if all(str(k) == str(data.get(k, '')) for k in keys):
                                            # This looks like translation data, skip it
                                            continue
                                        
                                        print(f"[FedWatch] Found JSON data in script tag! Keys: {keys}")
                                        # Try to parse this data
                                        parsed = self._parse_json_data(data)
                                        if parsed and parsed.get('probabilities'):
                                            print(f"[FedWatch] Parsed {len(parsed['probabilities'])} probabilities")
                                            probabilities.extend(parsed['probabilities'])
                                            if parsed.get('current_rate') and not current_rate:
                                                current_rate = parsed['current_rate']
                                            if parsed.get('meeting_date') and not meeting_date:
                                                meeting_date = parsed['meeting_date']
                                except json.JSONDecodeError:
                                    continue
                                except Exception as e:
                                    print(f"[FedWatch] Error parsing JSON: {e}")
                                    continue
            
            # Strategy 2: Look for data attributes
            elements = soup.find_all(attrs={'data-chart': True})
            for elem in elements:
                data_attr = elem.get('data-chart')
                try:
                    data = json.loads(data_attr)
                    parsed = self._parse_json_data(data)
                    if parsed:
                        if parsed.get('probabilities'):
                            probabilities.extend(parsed['probabilities'])
                        if parsed.get('current_rate') and not current_rate:
                            current_rate = parsed['current_rate']
                except:
                    pass
            
            # Strategy 3: Look for tables (PRIORITY - investing.com uses tables)
            tables = soup.find_all('table')
            print(f"[FedWatch] Found {len(tables)} tables, parsing for rate data...")
            
            # The first table usually contains the most recent meeting data
            for table_idx, table in enumerate(tables):
                rows = table.find_all('tr')
                if not rows:
                    continue
                
                # Check if this table has the expected header structure
                header_row = rows[0]
                header_cells = [th.get_text(strip=True).lower() for th in header_row.find_all(['th', 'td'])]
                
                # Look for tables with "Target Rate" and "Current Probability" headers
                if 'target rate' in ' '.join(header_cells) and 'probability' in ' '.join(header_cells):
                    print(f"[FedWatch] Found FedWatch table {table_idx + 1} with proper headers")
                    
                    # Parse data rows (skip header row)
                    for row in rows[1:]:
                        cells = row.find_all(['td', 'th'])
                        if len(cells) >= 2:
                            rate_text = cells[0].get_text(strip=True)
                            prob_text = cells[1].get_text(strip=True)  # Current Probability column
                            
                            # Validate rate format (should be like "3.25 - 3.50" or "325-350")
                            if not ('-' in rate_text or '–' in rate_text):
                                continue
                            
                            # Extract probability percentage
                            prob_value = None
                            if '%' in prob_text:
                                try:
                                    prob_value = float(prob_text.replace('%', '').strip())
                                except:
                                    pass
                            
                            if prob_value is not None and 0 < prob_value <= 100:
                                # Convert rate format if needed (3.25-3.50 to 325-350 for consistency)
                                rate_range = rate_text
                                # If it's in decimal format (3.25-3.50), convert to basis points (325-350)
                                if '.' in rate_text:
                                    try:
                                        parts = re.split(r'[-–]', rate_text)
                                        if len(parts) == 2:
                                            low = float(parts[0].strip()) * 100
                                            high = float(parts[1].strip()) * 100
                                            rate_range = f"{int(low)}-{int(high)}"
                                    except:
                                        pass  # Keep original format if conversion fails
                                
                                probabilities.append({
                                    'rate_range': rate_range,
                                    'probability': prob_value
                                })
                                print(f"[FedWatch] Found: {rate_range} = {prob_value}%")
                    
                    # If we found probabilities in this table, use it (first table is usually most recent)
                    if probabilities:
                        print(f"[FedWatch] Successfully extracted {len(probabilities)} probabilities from table")
                        break
                
                # Fallback: Try to parse any table with rate-like data
                if not probabilities:
                    for row in rows:
                        cells = row.find_all(['td', 'th'])
                        if len(cells) >= 2:
                            cell_text = ' '.join([c.get_text(strip=True) for c in cells])
                            if '%' in cell_text and ('rate' in cell_text.lower() or '-' in cell_text):
                                rate_text = cells[0].get_text(strip=True)
                                prob_text = cells[1].get_text(strip=True)
                                
                                if '%' in prob_text:
                                    try:
                                        prob_value = float(prob_text.replace('%', '').strip())
                                        if 0 < prob_value <= 100 and ('-' in rate_text or '–' in rate_text):
                                            probabilities.append({
                                                'rate_range': rate_text,
                                                'probability': prob_value
                                            })
                                    except:
                                        pass
            
            # Strategy 4: Look for text patterns in the page (e.g., "325-350: 23.2%")
            # This is often the most reliable method since the page might render the data as text
            page_text = soup.get_text()
            print(f"[FedWatch] Searching page text (length: {len(page_text)}) for rate/probability patterns...")
            
            rate_prob_patterns = [
                r'(\d+[-–]\d+)\s*(?:bps?|basis\s*points?)?\s*[:=]\s*(\d+\.?\d*)%',
                r'(\d+[-–]\d+)\s+(\d+\.?\d*)%',
                r'Target\s+rate\s+(\d+[-–]\d+).*?(\d+\.?\d*)%',
                r'(\d{3,4}[-–]\d{3,4})\s*[:=]\s*(\d+\.?\d*)%',  # More specific: 3-4 digit ranges
            ]
            
            for pattern in rate_prob_patterns:
                matches = re.findall(pattern, page_text, re.IGNORECASE)
                print(f"[FedWatch] Pattern '{pattern}' found {len(matches)} matches")
                for rate_str, prob_str in matches:
                    try:
                        prob_value = float(prob_str)
                        # Validate: probabilities should be between 0-100, and rate ranges should be reasonable (200-600 bps)
                        rate_nums = re.findall(r'\d+', rate_str)
                        if rate_nums:
                            min_rate = int(rate_nums[0])
                            # Fed rates are typically between 200-600 bps (2%-6%)
                            if 200 <= min_rate <= 600 and 0 < prob_value <= 100:
                                # Check if we already have this rate
                                if not any(p['rate_range'] == rate_str for p in probabilities):
                                    probabilities.append({
                                        'rate_range': rate_str,
                                        'probability': prob_value
                                    })
                                    print(f"[FedWatch] Found from text pattern: {rate_str} = {prob_value}%")
                    except:
                        pass
            
            # Look for current rate
            current_rate_patterns = [
                r'current\s+target\s+rate.*?is\s+(\d+[-–]\d+)',
                r'current\s+rate.*?(\d+[-–]\d+)',
                r'target\s+rate.*?(\d+[-–]\d+)',
            ]
            for pattern in current_rate_patterns:
                match = re.search(pattern, page_text, re.IGNORECASE)
                if match:
                    current_rate = match.group(1)
                    print(f"[FedWatch] Found current rate: {current_rate}")
                    break
            
            # Look for meeting date
            meeting_date_patterns = [
                r'(\d{1,2}[/-]\d{1,2}[/-]\d{2,4})',
                r'(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+\d{1,2},?\s+\d{4}',
            ]
            for pattern in meeting_date_patterns:
                match = re.search(pattern, page_text, re.IGNORECASE)
                if match:
                    meeting_date = match.group(0)
                    print(f"[FedWatch] Found meeting date: {meeting_date}")
                    break
            
            # Sort probabilities by rate
            try:
                def parse_rate(rate_str):
                    numbers = re.findall(r'\d+', str(rate_str))
                    return int(numbers[0]) if numbers else 0
                probabilities.sort(key=lambda x: parse_rate(x['rate_range']))
            except:
                pass
            
            return {
                'meeting_date': meeting_date,
                'current_rate': current_rate or 'Unknown',
                'probabilities': probabilities
            }
            
        except Exception as e:
            print(f"[FedWatch] Error parsing HTML: {e}")
            import traceback
            traceback.print_exc()
        
        return None
    
    def _parse_json_data(self, data: any) -> Optional[Dict]:
        """Parse JSON data structure."""
        try:
            probabilities = []
            current_rate = None
            meeting_date = None
            
            if isinstance(data, dict):
                # First, check for common structures
                # Structure 1: Direct probabilities array
                if 'probabilities' in data:
                    probs = data['probabilities'] if isinstance(data['probabilities'], list) else []
                    for item in probs:
                        if isinstance(item, dict):
                            rate = (item.get('rate') or item.get('rate_range') or 
                                   item.get('range') or item.get('target_rate') or
                                   item.get('rateRange'))
                            prob = (item.get('probability') or item.get('prob') or 
                                  item.get('pct') or item.get('percent') or
                                  item.get('value') or item.get('p'))
                            if rate and prob is not None:
                                try:
                                    prob_float = float(prob)
                                    if 0 <= prob_float <= 100:
                                        probabilities.append({
                                            'rate_range': str(rate),
                                            'probability': prob_float
                                        })
                                except:
                                    pass
                
                # Structure 2: Data array
                if 'data' in data and isinstance(data['data'], list):
                    for item in data['data']:
                        if isinstance(item, dict):
                            rate = (item.get('rate') or item.get('rate_range') or 
                                   item.get('range') or item.get('target_rate'))
                            prob = (item.get('probability') or item.get('prob') or 
                                  item.get('pct') or item.get('percent'))
                            if rate and prob is not None:
                                try:
                                    prob_float = float(prob)
                                    if 0 <= prob_float <= 100:
                                        probabilities.append({
                                            'rate_range': str(rate),
                                            'probability': prob_float
                                        })
                                except:
                                    pass
                
                # Structure 3: Rates object with probabilities as values
                if 'rates' in data:
                    rates_data = data['rates']
                    if isinstance(rates_data, dict):
                        for rate_str, prob_value in rates_data.items():
                            try:
                                prob_float = float(prob_value)
                                if 0 <= prob_float <= 100:
                                    probabilities.append({
                                        'rate_range': str(rate_str),
                                        'probability': prob_float
                                    })
                            except:
                                pass
                
                # Extract current rate
                current_rate = (data.get('current_rate') or data.get('currentRate') or
                              data.get('current_target_rate') or data.get('currentTargetRate') or
                              data.get('target_rate') or data.get('targetRate'))
                
                # Extract meeting date
                meeting_date = (data.get('meeting_date') or data.get('meetingDate') or
                              data.get('meeting') or data.get('nextMeeting') or
                              data.get('fomc_meeting') or data.get('fomcMeeting'))
                
                # Try to extract from nested structures
                if not probabilities:
                    # Look for any nested structure that might contain the data
                    for key, value in data.items():
                        if isinstance(value, list):
                            for item in value:
                                if isinstance(item, dict):
                                    rate = (item.get('rate') or item.get('rate_range') or 
                                           item.get('range') or item.get('target_rate'))
                                    prob = (item.get('probability') or item.get('prob') or 
                                          item.get('pct') or item.get('percent'))
                                    if rate and prob is not None:
                                        try:
                                            prob_float = float(prob)
                                            if 0 <= prob_float <= 100:
                                                probabilities.append({
                                                    'rate_range': str(rate),
                                                    'probability': prob_float
                                                })
                                        except:
                                            pass
            
            if probabilities:
                return {
                    'meeting_date': meeting_date,
                    'current_rate': str(current_rate) if current_rate else None,
                    'probabilities': probabilities
                }
        except Exception as e:
            print(f"[FedWatch] Error in _parse_json_data: {e}")
            import traceback
            traceback.print_exc()
        
        return None
    
    def fetch_fedwatch_data(self) -> Optional[Dict]:
        """Fetch and parse FedWatch Tool data from CME website.
        
        Returns:
            Dict with:
                - meeting_date: str - Next FOMC meeting date
                - current_rate: str - Current target rate range
                - probabilities: List[Dict] - List of {rate_range: str, probability: float}
        """
        url = self.FEDWATCH_URL
        
        print("="*60)
        print("[FedWatch] Fetching main FedWatch page...")
        print("="*60)
        
        response = self.fetch_with_retries(url)
        
        if not response:
            print("\n[FedWatch] ❌ Failed to fetch page after all attempts")
            # Try mock data as fallback if enabled
            use_mock = os.environ.get('FEDWATCH_USE_MOCK', 'false').lower() == 'true'
            if use_mock:
                print("[FedWatch] Using mock data as fallback")
                return self._get_mock_data()
            return None
        
        # Extract data from HTML
        data = self.extract_data_from_html(response.text)
        
        if data and data.get('probabilities') and len(data['probabilities']) > 0:
            print(f"\n[FedWatch] ✅ Successfully extracted {len(data['probabilities'])} probabilities")
            return data
        else:
            print("\n[FedWatch] ⚠️  Could not extract structured data from static HTML")
            print("[FedWatch] Note: CME FedWatch page uses JavaScript to load data dynamically")
            print("[FedWatch] Static HTML scraping may not work for this React-based page")
            
            # Try mock data as fallback if enabled
            use_mock = os.environ.get('FEDWATCH_USE_MOCK', 'false').lower() == 'true'
            if use_mock:
                print("[FedWatch] Using mock data as fallback")
                return self._get_mock_data()
            
            # Return empty structure - frontend can handle this gracefully
            return {
                'meeting_date': None,
                'current_rate': 'Unknown',
                'probabilities': []
            }
    
    def get_fedwatch_data(self, use_cache: bool = True) -> Optional[Dict]:
        """Get FedWatch data, using cache if available and recent.
        
        Args:
            use_cache: If True, use cached data if less than 1 hour old
            
        Returns:
            Dict with FedWatch data or None if fetch fails
        """
        # Check cache (1 hour TTL)
        if use_cache and self.cached_data and self.last_fetch:
            if datetime.now() - self.last_fetch < timedelta(hours=1):
                return self.cached_data
        
        # Fetch fresh data
        data = self.fetch_fedwatch_data()
        if data:
            self.cached_data = data
            self.last_fetch = datetime.now()
        
        return data
    
    def _get_mock_data(self) -> Dict:
        """Return mock FedWatch data for testing/fallback."""
        return {
            'meeting_date': None,
            'current_rate': '350-375',
            'probabilities': [
                {'rate_range': '325-350', 'probability': 23.2},
                {'rate_range': '350-375', 'probability': 76.8},
            ]
        }


# Test the service
if __name__ == "__main__":
    fedwatch_service = FedWatchService()
    data = fedwatch_service.fetch_fedwatch_data()
    print(json.dumps(data, indent=2) if data else "No data")
