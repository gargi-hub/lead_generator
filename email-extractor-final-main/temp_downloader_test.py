import os
import pandas as pd

os.makedirs('input', exist_ok=True)
if not os.path.exists('input/websites.xlsx'):
    df = pd.DataFrame({'domain_url': ['https://5280finds.com'], 'emails': ['']})
    df.to_excel('input/websites.xlsx', index=False)

print('INPUT exists', os.path.exists('input/websites.xlsx'))

from crawler.downloader import Downloader

try:
    d = Downloader()
    p = d.download('https://5280finds.com')
    print('status', p.status_code)
    print('success', p.success)
    print('url', p.url)
    print('final_url', p.final_url)
    print('content_type', p.content_type)
    print('html_len', len(p.html))
    print('html_start', p.html[:200])
except Exception as e:
    print('error', type(e).__name__, e)
