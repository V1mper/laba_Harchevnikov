"""PDF-документы: товарная накладная по заказу и пакет документов рейса (сводная накладная + накладные заказов).
Кириллица: шрифт DejaVu лежит в static/fonts, при его отсутствии берётся Arial/Liberation из системы."""
import io
import os
from datetime import datetime
from xml.sax.saxutils import escape

from reportlab.graphics import renderSVG
from reportlab.graphics.barcode.qr import QrCodeWidget
from reportlab.graphics.shapes import Drawing
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import KeepTogether, PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

_HERE = os.path.dirname(os.path.abspath(__file__))
_DIRS = [os.path.join(_HERE, "static", "fonts"), "/usr/share/fonts/truetype/dejavu", "/usr/share/fonts/truetype/liberation",
         "C:/Windows/Fonts", "/Library/Fonts", "/System/Library/Fonts/Supplemental"]
_PAIRS = [("DejaVuSans.ttf", "DejaVuSans-Bold.ttf"), ("arial.ttf", "arialbd.ttf"), ("Arial.ttf", "Arial Bold.ttf"),
          ("LiberationSans-Regular.ttf", "LiberationSans-Bold.ttf")]
_ready = False
BLUE, GRAY, LINE = colors.HexColor("#0a4f9e"), colors.HexColor("#5b6b7c"), colors.HexColor("#9aa7b5")


def _register():
    global _ready
    if _ready:
        return
    for regular, bold in _PAIRS:
        for folder in _DIRS:
            r, b = os.path.join(folder, regular), os.path.join(folder, bold)
            if os.path.exists(r) and os.path.exists(b):
                pdfmetrics.registerFont(TTFont("S4", r))
                pdfmetrics.registerFont(TTFont("S4B", b))
                _ready = True
                return
    raise RuntimeError("Не найден шрифт с кириллицей. Положите DejaVuSans.ttf и DejaVuSans-Bold.ttf в static/fonts")


def rub(value):
    return f"{value:,.2f}".replace(",", " ").replace(".", ",") + " ₽"


def kg(value):
    return f"{value:,.1f}".replace(",", " ").replace(".", ",") + " кг"


def _styles():
    base = dict(fontName="S4", fontSize=9, leading=12)
    return {
        "p": ParagraphStyle("p", **base), "b": ParagraphStyle("b", **{**base, "fontName": "S4B"}),
        "r": ParagraphStyle("r", **base, alignment=2), "rb": ParagraphStyle("rb", **{**base, "fontName": "S4B"}, alignment=2),
        "c": ParagraphStyle("c", **base, alignment=1), "s": ParagraphStyle("s", fontName="S4", fontSize=7.5, leading=10, textColor=GRAY),
        "h1": ParagraphStyle("h1", fontName="S4B", fontSize=15, leading=19, alignment=1),
        "h2": ParagraphStyle("h2", fontName="S4B", fontSize=10.5, leading=14, textColor=BLUE, spaceBefore=6, spaceAfter=3),
        "th": ParagraphStyle("th", fontName="S4B", fontSize=8, leading=10, alignment=1, textColor=colors.white),
    }


def _p(text, style):
    return Paragraph(escape(str(text)), style)


def qr_drawing(url, size=72):
    widget = QrCodeWidget(url)
    x1, y1, x2, y2 = widget.getBounds()
    drawing = Drawing(size, size, transform=[size / (x2 - x1), 0, 0, size / (y2 - y1), 0, 0])
    drawing.add(widget)
    return drawing


def qr_svg(url, size=150):
    """QR-код как inline SVG для веб-страниц."""
    svg = renderSVG.drawToString(qr_drawing(url, size))
    return svg[svg.index("<svg"):]


def _kv(rows, S, widths=(38 * mm, 142 * mm)):
    table = Table([[_p(k, S["s"]), _p(v, S["p"])] for k, v in rows], colWidths=list(widths))
    table.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("LINEBELOW", (0, 0), (-1, -1), 0.3, LINE),
                               ("TOPPADDING", (0, 0), (-1, -1), 3), ("BOTTOMPADDING", (0, 0), (-1, -1), 3), ("LEFTPADDING", (0, 0), (-1, -1), 0)]))
    return table


def _grid(data, widths, S, num_cols=(), foot=0):
    header = [Paragraph(escape(h), S["th"]) for h in data[0]]
    body = [[_p(c, S["r"] if i in num_cols else S["p"]) for i, c in enumerate(r)] for r in data[1:]]
    table = Table([header] + body, colWidths=widths, repeatRows=1)
    style = [("BACKGROUND", (0, 0), (-1, 0), BLUE), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("GRID", (0, 0), (-1, -1), 0.4, LINE),
             ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
             ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f3f6fa")])]
    table.setStyle(TableStyle(style))
    return table


def _signatures(labels, S):
    cells = [[_p(t, S["s"]) for t in labels]]
    lines = [[_p("_______________ / _______________", S["p"]) for _ in labels]]
    hints = [[_p("подпись / расшифровка", S["s"]) for _ in labels]]
    table = Table(cells + lines + hints, colWidths=[180 * mm / len(labels)] * len(labels), rowHeights=[None, 16, None])
    table.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "BOTTOM"), ("LEFTPADDING", (0, 0), (-1, -1), 0)]))
    return KeepTogether([Spacer(1, 10), table, Spacer(1, 4), _p("М.П.", S["s"])])


def _qr_block(url, status_text, S):
    box = Table([[qr_drawing(url), [_p("Проверка груза", S["b"]), Spacer(1, 2), _p("Отсканируйте код камерой телефона или откройте ссылку. "
               "Страница показывает, что за груз перевозится и на каком он этапе, и не требует входа в систему.", S["s"]), Spacer(1, 3),
               _p(url, S["s"]), Spacer(1, 3), _p(f"Статус на момент печати: {status_text}", S["b"])]]], colWidths=[32 * mm, 146 * mm])
    box.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("BOX", (0, 0), (-1, -1), 0.6, LINE), ("LEFTPADDING", (0, 0), (-1, -1), 8), ("TOPPADDING", (0, 0), (-1, -1), 8), ("BOTTOMPADDING", (0, 0), (-1, -1), 8)]))
    return KeepTogether([Spacer(1, 8), box])


def _order_story(o, co, url, S):
    st = [_p(f"ТОВАРНАЯ НАКЛАДНАЯ № {o['num']}", S["h1"]), _p(f"от {o['date']}", S["c"]), Spacer(1, 8)]
    ship = f"{co['name']}, ИНН {co['inn']}, КПП {co['kpp']}, {co['address']}, тел. {co['phone']}"
    rows = [("Грузоотправитель", ship), ("Грузополучатель", f"{o['customer']}, ИНН {o['inn']}, {o['address']}"),
            ("Основание", f"Заказ покупателя {o['so']} от {o['date']}")]
    t = o.get("trip")
    if t:
        rows.append(("Перевозка", f"Рейс {t['num']} · водитель {t['driver']}, тел. {t['phone']} · {t['vehicle']}"))
        rows.append(("Маршрут", t["route"]))
    else:
        rows.append(("Перевозка", "Рейс ещё не назначен"))
    st += [_kv(rows, S), Spacer(1, 8)]
    data = [["№", "Код", "Наименование товара", "Ед.", "Кол-во", "Цена, ₽", "Масса, кг", "Сумма, ₽"],
            ["1", o["sku"], o["name"], o["unit"], str(o["qty"]), rub(o["total"] / o["qty"])[:-2], f"{o['weight']:.1f}".replace(".", ","), rub(o["total"])[:-2]]]
    st.append(_grid(data, [8 * mm, 22 * mm, 50 * mm, 10 * mm, 19 * mm, 24 * mm, 19 * mm, 28 * mm], S, num_cols=(4, 5, 6, 7)))
    vat = o["total"] * 20 / 120
    tot = Table([[_p("Итого к оплате (с НДС):", S["b"]), _p(rub(o["total"]), S["rb"])], [_p("в том числе НДС 20%:", S["p"]), _p(rub(vat), S["r"])],
                 [_p("Общая масса груза:", S["p"]), _p(kg(o["weight"]), S["r"])]], colWidths=[130 * mm, 50 * mm])
    tot.setStyle(TableStyle([("TOPPADDING", (0, 0), (-1, -1), 2), ("BOTTOMPADDING", (0, 0), (-1, -1), 2)]))
    st += [Spacer(1, 6), tot, _p("Всего наименований 1, мест: 1. Груз упакован, повреждений при погрузке не выявлено.", S["s"]),
           _signatures(["Отпуск груза разрешил (кладовщик)", "Груз принял (водитель-экспедитор)", "Груз получил (грузополучатель)"], S),
           _qr_block(url, o["state"], S)]
    return st


def _trip_story(trip, orders, co, trip_url, S):
    st = [_p(f"ТРАНСПОРТНАЯ НАКЛАДНАЯ № {trip['num']}", S["h1"]), _p("Сводная ведомость груза рейса", S["c"]), Spacer(1, 8)]
    rows = [("Перевозчик", f"{co['name']} (собственный автопарк), ИНН {co['inn']}, {co['address']}"),
            ("Водитель", f"{trip['driver']}, тел. {trip['phone']}, в/у {trip['license']}"),
            ("Транспортное средство", f"{trip['vehicle']} · грузоподъёмность {kg(trip['capacity'])}"),
            ("Маршрут", trip["route"]), ("Рейс сформирован", trip["created"]), ("Отправление", trip["departed"] or "ещё не отправлен"),
            ("Статус рейса", trip["state"])]
    st += [_kv(rows, S), _p("Перечень грузов", S["h2"])]
    data = [["№", "Накладная", "Грузополучатель", "Адрес доставки", "Груз", "Масса, кг", "Статус"]]
    for i, o in enumerate(orders, 1):
        data.append([str(i), o["num"], o["customer"], o["address"], f"{o['name']} × {o['qty']}", f"{o['weight']:.1f}".replace(".", ","), o["state"]])
    st.append(_grid(data, [7 * mm, 24 * mm, 36 * mm, 37 * mm, 38 * mm, 16 * mm, 22 * mm], S, num_cols=(5,)))
    weight = sum(o["weight"] for o in orders)
    load = weight / trip["capacity"] * 100 if trip["capacity"] else 0
    st += [Spacer(1, 6), _p(f"Заказов в рейсе: {len(orders)} · общая масса: {kg(weight)} · загрузка автомобиля: {load:.0f}%".replace(".", ","), S["b"]),
           _p("К накладной приложены товарные накладные по каждому заказу (следующие страницы). Документ предъявляется по требованию "
              "грузополучателей и контролирующих органов.", S["s"]),
           _signatures(["Груз передал (кладовщик)", "Груз принял (водитель)"], S), _qr_block(trip_url, trip["state"], S)]
    return st


def _build(story, title):
    _register()
    buf = io.BytesIO()
    stamp = datetime.now().strftime("%d.%m.%Y %H:%M")

    def footer(canvas, doc):
        canvas.saveState()
        canvas.setFont("S4", 7.5)
        canvas.setFillColor(GRAY)
        canvas.drawString(15 * mm, 9 * mm, f"S/4HANA Lite · документ сформирован {stamp}")
        canvas.drawRightString(195 * mm, 9 * mm, f"стр. {doc.page}")
        canvas.restoreState()

    SimpleDocTemplate(buf, pagesize=A4, leftMargin=15 * mm, rightMargin=15 * mm, topMargin=14 * mm, bottomMargin=16 * mm,
                      title=title, author="S/4HANA Lite").build(story, onFirstPage=footer, onLaterPages=footer)
    return buf.getvalue()


def order_pdf(order, company, url):
    _register()
    return _build(_order_story(order, company, url, _styles()), f"Накладная {order['num']}")


def trip_pdf(trip, orders, company, trip_url, order_urls):
    """Пакет документов рейса: страница сводной накладной + накладная на каждый заказ."""
    _register()
    S = _styles()
    story = _trip_story(trip, orders, company, trip_url, S)
    for o in orders:
        story.append(PageBreak())
        story += _order_story(o, company, order_urls[o["num"]], S)
    return _build(story, f"Рейс {trip['num']}")
