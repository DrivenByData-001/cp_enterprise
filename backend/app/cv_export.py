"""Export the saved employment narrative; never include internal evidence handles."""
from io import BytesIO
from datetime import date
from xml.sax.saxutils import escape


def date_label(value):
    try:
        return date.fromisoformat(str(value)[:10]).strftime('%b %Y')
    except ValueError:
        return str(value) if value else 'Date not recorded'


def sections(content):
    yield 'heading', 'Profile'
    yield 'paragraph', content['profile_summary']['text']
    yield 'heading', 'Professional experience'
    for entry in content.get('experience', []):
        yield 'employment', ' | '.join(str(entry[k]) for k in ('title', 'organisation') if entry.get(k))
        start, end = entry.get('start_date'), entry.get('end_date')
        if start or end:
            yield 'dates', f'{date_label(start)} – {date_label(end) if end else "Present"}'
        for bullet in entry.get('bullets', []):
            yield 'bullet', bullet['text']
    for key, title in [('skills', 'Core capabilities'), ('qualifications', 'Qualifications')]:
        if content.get(key):
            yield 'heading', title
            for block in content[key]:
                yield 'bullet', block['text']


def export_cv(content, format, name='', contact=''):
    output = BytesIO()
    if format == 'docx':
        from docx import Document
        from docx.shared import Inches, Pt, Mm, RGBColor
        doc = Document()
        section = doc.sections[0]
        section.page_width, section.page_height = Mm(210), Mm(297)
        section.top_margin = section.bottom_margin = Inches(.65)
        section.left_margin = section.right_margin = Inches(.75)
        for style_name in ('Normal', 'List Bullet', 'Title', 'Heading 1', 'Heading 2'):
            style = doc.styles[style_name]
            style.font.name = 'Arial'
            style.font.color.rgb = RGBColor(0, 0, 0)
            style.font.size = Pt({'Title': 22, 'Heading 1': 14, 'Heading 2': 11}.get(style_name, 10.5))
            style.paragraph_format.line_spacing = 1.08
            style.paragraph_format.space_before = Pt(10 if style_name.startswith('Heading') else 0)
            style.paragraph_format.space_after = Pt(4)
            for border in style.element.xpath('./w:pPr/w:pBdr'):
                border.getparent().remove(border)
        if name:
            doc.add_heading(name, 0)
        if contact:
            doc.add_paragraph(contact)
        for kind, text in sections(content):
            if kind == 'heading':
                doc.add_heading(text, 1)
            elif kind == 'employment':
                doc.add_heading(text, 2)
            else:
                p = doc.add_paragraph(text, 'List Bullet' if kind == 'bullet' else None)
                p.paragraph_format.space_after = Pt(6)
                if kind == 'dates':
                    p.paragraph_format.keep_with_next = True
        doc.save(output)
        return output.getvalue(), 'application/vnd.openxmlformats-officedocument.wordprocessingml.document'
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.enums import TA_LEFT
    from reportlab.lib.pagesizes import A4
    from reportlab.platypus import SimpleDocTemplate, Paragraph
    styles = getSampleStyleSheet()
    styles.add(ParagraphStyle('CVBody', fontName='Helvetica', fontSize=10, leading=14, spaceAfter=7, alignment=TA_LEFT))
    styles.add(ParagraphStyle('CVBullet', parent=styles['CVBody'], leftIndent=12, firstLineIndent=-9))
    styles.add(ParagraphStyle('CVDates', parent=styles['CVBody'], keepWithNext=True))
    flow = []
    if name:
        flow.append(Paragraph(escape(name), styles['Title']))
    if contact:
        flow.append(Paragraph(escape(contact), styles['CVBody']))
    style_names = {'heading': 'Heading1', 'employment': 'Heading2', 'dates': 'CVDates', 'bullet': 'CVBullet', 'paragraph': 'CVBody'}
    for kind, text in sections(content):
        flow.append(Paragraph(('• ' if kind == 'bullet' else '') + escape(text).replace('\n', '<br/>'), styles[style_names[kind]]))
    SimpleDocTemplate(output, pagesize=A4, rightMargin=46, leftMargin=46, topMargin=42, bottomMargin=42).build(flow)
    return output.getvalue(), 'application/pdf'
