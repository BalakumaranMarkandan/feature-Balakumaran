import os
import io
import json
from pathlib import Path
from jinja2 import Environment, FileSystemLoader
from xhtml2pdf import pisa
from app.config import app_config

class BrdService:
    def __init__(self):
        self.templates_dir = Path(__file__).parent.parent / "templates"
        self.env = Environment(loader=FileSystemLoader(str(self.templates_dir)))

    def generate_brd_pdf(self, repo_url: str, session_id: str = "default_session") -> bytes:
        from app.services.remote_cache_service import remote_cache_service
        
        repo_name = repo_url.split('/')[-1]
        cache_data = remote_cache_service.load_report(session_id, repo_name, "last_analysis.json")

        if not cache_data:
            raise Exception("No analysis data found for this repository.")

        full_brd_report = cache_data.get("fullBrdReport", {})
        if not full_brd_report:
            raise Exception("BRD Summary not generated for this repository.")

        # Prepare template variables
        template_vars = full_brd_report

        # Render HTML
        template = self.env.get_template("brd_full_template.html")
        html_out = template.render(template_vars)

        # Convert to PDF
        pdf_buffer = io.BytesIO()
        pisa_status = pisa.CreatePDF(io.StringIO(html_out), dest=pdf_buffer)

        if pisa_status.err:
            raise Exception("Error during PDF generation")

        return pdf_buffer.getvalue()

brd_service = BrdService()
