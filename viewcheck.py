"""Open viewer.html in headless Chrome, load a 4-layer file, check the page draws, filters by layer, replays and shows finding cards."""
import sys, json
from playwright.sync_api import sync_playwright
html, gcode, shot = sys.argv[1:4]
with sync_playwright() as p:
    b = p.chromium.launch(); pg = b.new_page(viewport={"width": 1300, "height": 850}); errs = []
    pg.on("pageerror", lambda e: errs.append(str(e))); pg.on("console", lambda m: errs.append(m.text) if m.type == "error" else None)
    pg.goto("file://" + html); pg.set_input_files("#file", gcode); pg.wait_for_timeout(600)
    opts = pg.eval_on_selector_all("#layer option", "o=>o.map(x=>x.value)")
    def colored():
        return pg.evaluate("""()=>{const c=document.getElementById('view');const d=c.getContext('2d').getImageData(0,0,c.width,c.height).data;let gray=0,col=0,n=0;
          for(let i=0;i<d.length;i+=4){if(d[i+3]==0)continue;const r=d[i],g=d[i+1],bl=d[i+2];if(Math.abs(r-g)<12&&Math.abs(g-bl)<12){if(r>90&&r<200)gray++}else if(Math.max(r,g,bl)-Math.min(r,g,bl)>60)col++;}return [gray,col]}""")
    all_px = colored(); cards = pg.eval_on_selector_all("#cards > *", "e=>e.length")
    pg.select_option("#layer", opts[-1]); pg.wait_for_timeout(200); l4 = colored()
    pg.select_option("#layer", "all"); pg.click("#replay"); pg.wait_for_timeout(400); mid = pg.inner_text("#readout"); pg.wait_for_timeout(1500)
    pg.screenshot(path=shot)
    print(json.dumps({"layer_options": opts, "pixels_all_gray_colour": all_px, "pixels_top_layer_gray_colour": l4, "finding_cards": cards, "readout_during_replay": mid[:80], "status": pg.inner_text("#status")[:80], "page_errors": errs}))
    assert len(opts) >= 5 and all_px[1] > 500 and all_px[0] > 20 and cards >= 3 and not errs
    assert l4[1] < all_px[1], "top layer filter did not reduce coloured pixels"
    print("VIEWER OK")
