import asyncio, sys
sys.path.insert(0, '/AstrBot/data/plugins/astrbot_plugin_bililive_info')
from dynamic_shot import screenshot_dynamic

async def main():
    # 拿一条真实动态 id
    import json, urllib.request
    req = urllib.request.Request('http://192.168.1.135:8800/bililive/api/dynamics?uid=375191059&limit=1',
                                 headers={'User-Agent': 'Mozilla/5.0'})
    d = json.load(urllib.request.urlopen(req, timeout=15))
    items = d.get('items') or []
    if not items:
        print('无动态可测'); return
    it = items[0]
    dyn_id = str(it.get('id') or '')
    import datetime
    ts = int(it.get('pubTime') or 0)
    if ts > 1e11: ts //= 1000
    t = datetime.datetime.fromtimestamp(ts).strftime('%Y-%m-%d %H:%M')
    author = str(it.get('author') or '')
    footer = f'{t} · AstrBot x {author} · 数据来源：汐汐工具箱'
    print('动态:', dyn_id)
    print('底栏:', footer)

    png = await screenshot_dynamic(dyn_id, footer_text=footer)
    if png:
        open('/tmp/footer_test.png', 'wb').write(png)
        print('✅ 输出', len(png), 'bytes')
    else:
        print('❌ 截图失败')
    from dynamic_shot import close_browser
    await close_browser()

asyncio.run(main())
