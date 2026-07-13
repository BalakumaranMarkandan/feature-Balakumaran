import os
import re
import json
from pathlib import Path
from urllib.parse import urljoin, urlsplit
from fastapi import APIRouter, Response, BackgroundTasks, WebSocket, WebSocketDisconnect, Request, Depends
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.background import BackgroundTask
import httpx
from app.models import (
    AnalyzeRequest, AnalysisResponse,
    MigrateRequest, MigrationResponse, TaskResponse,
    ConvertRequest, ConversionResponse,
    ChatRequest, ChatResponse,
    ExecutionStatus, ExecutionResult,
    RunStartRequest, RunStatusResponse,
    ValidateRepoRequest, ValidateRepoResponse
)
from app.tasks import run_background_migration
from celery.result import AsyncResult
from app.config import app_config
from app.services.rag_service import rag_service
from app.services.analysis_service import analysis_service
from app.services.migration_service import migration_service
from app.services.code_conversion_service import code_conversion_service
from app.services.report_service import report_service
from app.services.execution_service import execution_service
from app.ai.ai_factory import AIFactory
import asyncio
import subprocess

router = APIRouter()
PREVIEW_PROXY_PREFIX = "/api/run/preview"

def get_session_id(request: Request) -> str:
    return getattr(request.state, "session_id", "default_session")


def get_backend_origin(request: Request) -> str:
    return str(request.base_url).rstrip("/")


def get_absolute_preview_url(request: Request, repo_name: str) -> str:
    return f"{get_backend_origin(request)}{PREVIEW_PROXY_PREFIX}/{repo_name}"


def attach_preview_url(status: dict, request: Request, repo_name: str) -> dict:
    payload = dict(status)
    preview_url = payload.get("previewUrl")
    if preview_url:
        if preview_url.startswith("/"):
            payload["previewUrl"] = f"{get_backend_origin(request)}{preview_url}"
        return payload

    if payload.get("status") in {"STARTING", "RUNNING", "SUCCESS", "RUNNING_JAVA"}:
        # Generate preview URL using the API proxy instead of direct localhost
        base_url = get_absolute_preview_url(request, repo_name)
        preferred_path = payload.get("preferredPreviewPath")
        if preferred_path:
            # Ensure proper concatenation without double slashes
            base_url = base_url.rstrip('/') + '/' + preferred_path.lstrip('/')
            
        payload["previewUrl"] = base_url
    return payload


def rewrite_html_preview_assets(html: str, proxy_prefix: str) -> str:
    """Keep common root-relative asset and form URLs inside the preview proxy."""
    replacements = (
        ('href="/', f'href="{proxy_prefix}/'),
        ('src="/', f'src="{proxy_prefix}/'),
        ('action="/', f'action="{proxy_prefix}/'),
        ("href='/", f"href='{proxy_prefix}/"),
        ("src='/", f"src='{proxy_prefix}/"),
        ("action='/", f"action='{proxy_prefix}/"),
        ("url(/", f"url({proxy_prefix}/"),
    )
    for old, new in replacements:
        html = html.replace(old, new)

    if "<base " not in html.lower():
        html = re.sub(
            r"(?i)</head>",
            f'<base href="{proxy_prefix}/"></head>',
            html,
            count=1,
        )

    return html

from app.services.remote_cache_service import remote_cache_service

def get_reports_dir():
    # Only used for temporary local generation if needed, but we prefer remote cache
    reports = Path("/tmp/testex_reports")
    reports.mkdir(exist_ok=True, parents=True)
    return reports

def save_report_to_file(filename: str, data: dict, session_id: str, repo_name: str):
    remote_cache_service.save_report(session_id, repo_name, filename, data)

def load_report_from_file(filename: str, session_id: str, repo_name: str) -> dict:
    return remote_cache_service.load_report(session_id, repo_name, filename)

@router.get("/status")
async def get_status():
    return {
        "ragInitialized": rag_service.is_initialized,
        "ragMessage": rag_service.initialization_status,
        "provider": app_config.ai_provider
    }

@router.post("/validate-repo", response_model=ValidateRepoResponse)
async def validate_repo(request: ValidateRepoRequest):
    return analysis_service.validate_repository(request.repoUrl, request.patToken)

@router.post("/analyze", response_model=AnalysisResponse)
async def analyze(request: AnalyzeRequest, session_id: str = Depends(get_session_id)):
    if request.provider:
        app_config.ai_provider = request.provider
        
    response = analysis_service.analyze_repository(
        request.repoUrl, 
        session_id,
        request.apiKey, 
        request.modelName, 
        request.githubToken, 
        request.localPath
    )
    repo_name = request.repoUrl.split('/')[-1]
    if repo_name.endswith(".git"):
        repo_name = repo_name[:-4]
    save_report_to_file("last_analysis.json", response.model_dump(), session_id, repo_name)
    return response

from fastapi.responses import Response
from app.services.brd_service import brd_service

@router.get("/brd/download/{reportId:path}")
async def download_brd(reportId: str, session_id: str = Depends(get_session_id)):
    try:
        pdf_bytes = brd_service.generate_brd(reportId, session_id=session_id)
        return Response(
            content=pdf_bytes,
            media_type="application/pdf",
            headers={"Content-Disposition": f'attachment; filename="BRD_{reportId}.pdf"'}
        )
    except Exception as e:
        from fastapi import HTTPException
        raise HTTPException(status_code=400, detail=str(e))

from app.services.api_test_case_service import api_test_case_service
from fastapi.responses import FileResponse

@router.get("/reports/api-test-cases/download/{repo_url:path}")
async def download_api_test_cases(repo_url: str, session_id: str = Depends(get_session_id)):
    try:
        html_file = api_test_case_service.generate_api_test_cases(repo_url, None, None, session_id=session_id)
        filename = f"api-functional-test-scope-{repo_url.split('/')[-1]}.html"
        return FileResponse(path=html_file, media_type="text/html", filename=filename, headers={"Content-Disposition": f'attachment; filename="{filename}"'})
    except Exception as e:
        from fastapi import HTTPException
        raise HTTPException(status_code=400, detail=str(e))

@router.get("/workflow/status/{repo_name}")
async def get_workflow_status(repo_name: str, session_id: str = Depends(get_session_id)):
    analysis_completed = False
    runner_completed = False

    try:
        from app.services.remote_cache_service import remote_cache_service
        data = remote_cache_service.load_report(session_id, repo_name, "last_analysis.json")
        if data and data.get("fullBrdReport"):
            analysis_completed = True
    except Exception:
        pass

    try:
        status = project_runner_service.get_status(repo_name).get("status")
        if status in ["RUNNING", "RUNNING_API", "SUCCESS", "SUCCESSFUL"]:
            runner_completed = True
    except Exception:
        pass

    return {
        "analysisCompleted": analysis_completed,
        "runnerCompleted": runner_completed
    }

from app.services.ui_test_case_service import ui_test_case_service

@router.get("/reports/ui-functional-test/download/{projectId:path}")
async def download_ui_test_cases(projectId: str):
    try:
        html_file = ui_test_case_service.generate_ui_test_cases(projectId, None, None)
        filename = f"ui-functional-test-scope-{projectId.split('/')[-1]}.html"
        return FileResponse(path=html_file, media_type="text/html", filename=filename, headers={"Content-Disposition": f'attachment; filename="{filename}"'})
    except Exception as e:
        from fastapi import HTTPException
        raise HTTPException(status_code=400, detail=str(e))

@router.post("/migrate", response_model=TaskResponse)
async def migrate(request: MigrateRequest, session_id: str = Depends(get_session_id)):
    if request.provider:
        app_config.ai_provider = request.provider
        
    task = run_background_migration.delay(
        request.repoUrl, 
        request.targetVersion,
        request.apiKey,
        request.modelName,
        request.provider,
        session_id
    )
    return TaskResponse(task_id=task.id, status="PENDING")

@router.get("/migrate/status/{task_id}")
async def migrate_status(task_id: str, session_id: str = Depends(get_session_id)):
    task_result = AsyncResult(task_id)
    if task_result.state == 'PENDING':
        return {"status": "PENDING"}
    elif task_result.state == 'SUCCESS':
        result = task_result.result
        save_report_to_file("last_migration.json", result, session_id, "global")
        return {"status": "SUCCESS", "result": result}
    elif task_result.state == 'FAILURE':
        return {"status": "FAILURE", "error": str(task_result.info)}
    else:
        return {"status": task_result.state}

@router.post("/system/run-ui-tests/{repo_name}")
async def system_run_ui_tests(repo_name: str, session_id: str = Depends(get_session_id)):
    with get_project_dir_context(session_id, repo_name) as project_dir:
        if not project_dir.exists():
            return JSONResponse(status_code=404, content={"message": "Project directory not found"})
    
        try:
            import os
            from app.services.project_runner_service import project_runner_service
            env = os.environ.copy()
        
            # Inject the correct base URL if the project is running
            if repo_name in project_runner_service.runs and project_runner_service.runs[repo_name].get("status") in ("RUNNING", "RUNNING_API"):
                port = project_runner_service.runs[repo_name].get("port")
                preferred_path = project_runner_service.runs[repo_name].get("preferred_preview_path")
                if port:
                    base_url = f"http://127.0.0.1:{port}"
                    if preferred_path:
                        base_url = base_url.rstrip("/") + "/" + preferred_path.lstrip("/")
                    env["BASE_URL"] = base_url
                    env["PLAYWRIGHT_BASE_URL"] = base_url

            # Run playwright tests in headed mode in a new visible console window.
            # Use cmd /k so the window stays open to show errors (e.g. if the app is not running).
            subprocess.Popen(
                ["cmd.exe", "/k", "npm install --prefer-offline && npx playwright test --headed"],
                cwd=str(project_dir),
                env=env,
                creationflags=subprocess.CREATE_NEW_CONSOLE
            )
            return {"status": "success", "message": "UI tests triggered in headed mode"}
        except Exception as e:
            return JSONResponse(status_code=500, content={"message": str(e)})

@router.post("/chat", response_model=ChatResponse)
@router.post("/chat", response_model=ChatResponse)
async def chat(request: ChatRequest):
    if request.provider:
        app_config.ai_provider = request.provider
        
    try:
        retrieved_docs = rag_service.search(request.message)
        
        rag_context = "System Knowledge Base Context:\n"
        for doc in retrieved_docs:
            rag_context += f"- Source: {doc['source']}\n{doc['content']}\n\n"
            
        reports_dir = get_reports_dir()
        last_analysis = reports_dir / "last_analysis.json"
        if last_analysis.exists():
            with open(last_analysis, "r", encoding="utf-8") as f:
                data = json.load(f)
                rag_context += "=== Current Repository Context ===\n"
                rag_context += f"- Project Name: {data.get('projectType')}\n"
                rag_context += f"- Java Version: {data.get('detectedJavaVersion')}\n"
                rag_context += f"- Frameworks: {data.get('frameworkVersions')}\n"
                rag_context += f"- Dependencies: {data.get('dependencies')}\n\n"
                
        last_migration = reports_dir / "last_migration.json"
        if last_migration.exists():
            with open(last_migration, "r", encoding="utf-8") as f:
                data = json.load(f)
                rag_context += "=== Current Testing Summary ===\n"
                rag_context += f"- Target Java Version: {data.get('targetVersion')}\n"
                rag_context += f"- Build Status: {data.get('buildStatus')}\n"
                rag_context += f"- Modified Files Count: {len(data.get('modifiedFiles', []))}\n\n"

        system_instruction = (
            "You are Laura, a highly helpful and expert Testing Assistant. "
            "Always answer the user's questions accurately and directly. "
            "If the question is about the repository, testing, or QA technical details, "
            "leverage the provided context (System Knowledge Base Context, Current Repository Context, and Current Testing Summary). "
            "If the question is general or unrelated to testing, "
            "answer it fully using your own general knowledge, keeping the tone polite, helpful, and professional. "
            "Provide concise, accurate, and markdown-formatted answers."
        )

        user_prompt = f"{rag_context}\nUser Question: {request.message}"
        
        ai_client = AIFactory.get_client()
        answer = ai_client.generate(user_prompt, system_instruction, request.apiKey, request.modelName)
        
        return ChatResponse(response=answer)
    except Exception as e:
        return ChatResponse(errorMessage=str(e))

@router.post("/convert", response_model=ConversionResponse)
async def convert(request: ConvertRequest, session_id: str = Depends(get_session_id)):
    if request.provider:
        app_config.ai_provider = request.provider
        
    response = code_conversion_service.convert_files(request.files, request.apiKey, request.modelName)
    if response.success:
        save_report_to_file("last_conversion.json", response.model_dump(), session_id, "global")
    return response

@router.get("/report/migration")
async def report_migration(session_id: str = Depends(get_session_id)):
    try:
        migration_data = load_report_from_file("last_migration.json", session_id, "global")
        if not migration_data:
            return JSONResponse(status_code=404, content={"error": "No migration report found. Please run a migration first."})
        
        response_obj = MigrationResponse(**migration_data)
        pdf_bytes = report_service.generate_migration_pdf(response_obj)
        
        return Response(
            content=pdf_bytes,
            media_type="application/pdf",
            headers={"Content-Disposition": "attachment; filename=JavaMigrationReports.pdf"}
        )
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})

@router.get("/report/conversion")
async def report_conversion(session_id: str = Depends(get_session_id)):
    try:
        conversion_data = load_report_from_file("last_conversion.json", session_id, "global")
        if not conversion_data:
            return JSONResponse(status_code=404, content={"error": "No conversion report found. Please run a code conversion first."})
        
        response_obj = ConversionResponse(**conversion_data)
        pdf_bytes = report_service.generate_conversion_pdf(response_obj)
        
        return Response(
            content=pdf_bytes,
            media_type="application/pdf",
            headers={"Content-Disposition": "attachment; filename=JavaConversionReports.pdf"}
        )
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})

@router.get("/download/python")
async def download_python(session_id: str = Depends(get_session_id)):
    try:
        conversion_data = load_report_from_file("last_conversion.json", session_id, "global")
        
        if not conversion_data:
            return JSONResponse(status_code=400, content={"error": "No converted code found."})
            
        converted_files = [ConvertedFile(**cf) for cf in conversion_data.get("convertedFiles", [])]
            
        analysis_data = None
        analysis_dict = load_report_from_file("last_analysis.json", session_id, "global")
        if analysis_dict:
            analysis_data = AnalysisResponse(**analysis_dict)
                
        zip_bytes = code_conversion_service.package_python_zip(converted_files, analysis_data)
        
        return Response(
            content=zip_bytes,
            media_type="application/octet-stream",
            headers={"Content-Disposition": "attachment; filename=python_converted_files.zip"}
        )
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})

from app.services.workspace_manager import workspace_manager
from contextlib import contextmanager

@contextmanager
def get_project_dir_context(session_id: str, repo_name: str, github_url: str = None):
    active_path = project_runner_service.get_active_workspace_path(repo_name)
    if active_path:
        yield active_path
    else:
        with workspace_manager.get_workspace(session_id, repo_name, github_url) as project_dir:
            yield project_dir

@router.get("/repositories/{repositoryId}/tree")
async def get_repository_tree(repositoryId: str, session_id: str = Depends(get_session_id)):
    with get_project_dir_context(session_id, repositoryId) as project_dir:
        print(f"DEBUG: get_repository_tree called with {repositoryId}. Checking {project_dir}. exists() = {project_dir.exists()}")
        if not project_dir.exists():
            return JSONResponse(status_code=404, content={"error": "Repository not found in workspace"})

        def build_tree(dir_path):
            tree = []
            try:
                for entry in sorted(os.scandir(dir_path), key=lambda e: (not e.is_dir(), e.name)):
                    if entry.name in [".git", "target", "node_modules", ".idea", ".vscode", "build", "__pycache__", ".venv", "venv", ".next", "dist"]:
                        continue
                
                    rel_path = str(Path(entry.path).relative_to(project_dir)).replace("\\", "/")
                    item = {"name": entry.name, "path": rel_path}
                    if entry.is_dir():
                        item["type"] = "folder"
                        item["children"] = build_tree(entry.path)
                    else:
                        item["type"] = "file"
                        item["extension"] = Path(entry.name).suffix.lstrip('.')
                    tree.append(item)
            except Exception:
                pass
            return tree

        return {"repositoryName": repositoryId, "nodes": build_tree(project_dir)}

@router.get("/repositories/{repositoryId}/files/content")
@router.get("/repositories/{repositoryId}/files/content")
async def get_repository_file_content(repositoryId: str, path: str, session_id: str = Depends(get_session_id)):
    with get_project_dir_context(session_id, repositoryId) as project_dir:
        if not project_dir.exists():
            return JSONResponse(status_code=404, content={"error": "Repository not found"})

        full_path = (project_dir / path).resolve()
    
        # Path traversal protection
        try:
            full_path.relative_to(project_dir.resolve())
        except ValueError:
            return JSONResponse(status_code=403, content={"error": "Access denied"})

        if not full_path.exists():
            return JSONResponse(status_code=404, content={"error": "File not found"})

        extension = full_path.suffix.lstrip('.')
    
        # Detect binary files
        is_binary = False
        try:
            with open(full_path, "rb") as f:
                sample = f.read(4096)
            if b"\x00" in sample:
                is_binary = True
        except Exception:
            is_binary = True
        
        binary_exts = {'png', 'jpg', 'jpeg', 'gif', 'ico', 'pdf', 'zip', 'tar', 'gz', 'jar', 'war', 'class', 'exe', 'dll', 'so', 'dylib'}
        if extension.lower() in binary_exts:
            is_binary = True

        if is_binary:
            return {
                "name": full_path.name,
                "path": path,
                "extension": extension,
                "language": extension,
                "content": "",
                "previewSupported": False
            }

        try:
            content = full_path.read_text(encoding='utf-8', errors='replace')
            return {
                "name": full_path.name,
                "path": path,
                "extension": extension,
                "language": extension,
                "content": content,
                "previewSupported": True
            }
        except Exception as e:
            return JSONResponse(status_code=500, content={"error": f"Error reading file: {e}"})

# Execution Module
# Execution Module
execution_log_queues = {}
execution_logs_history = {}
execution_results = {}

@router.post("/repository/{repo_name}/run/{version}")
async def run_repository(repo_name: str, version: str, background_tasks: BackgroundTasks, session_id: str = Depends(get_session_id)):
    key = f"{repo_name}_{version}"
    execution_log_queues[key] = []
    execution_logs_history[key] = []
    execution_results[key] = {
        "repository": repo_name,
        "version": version,
        "buildStatus": "Pending",
        "startupStatus": "Pending",
        "testStatus": "Pending"
    }

    async def bg_execute():
        def on_log(line: str):
            execution_logs_history[key].append(line)
            # Send to all connected queues
            for q in execution_log_queues.get(key, []):
                q.put_nowait(line)
                
        result = await execution_service.execute_repository(repo_name, version, on_log, session_id=session_id)
        result["logs"] = "".join(execution_logs_history[key])
        execution_results[key] = result
        
        # Send EOF
        for q in execution_log_queues.get(key, []):
            q.put_nowait(None)

    asyncio.create_task(bg_execute())
    return {"status": "started", "key": key}

@router.get("/repository/{repo_name}/execution-status/{version}")
async def get_execution_status(repo_name: str, version: str):
    key = f"{repo_name}_{version}"
    if key in execution_results:
        return execution_results[key]
    return {"status": "Not Found"}

@router.get("/repository/{repo_name}/logs/{version}")
async def get_execution_logs(repo_name: str, version: str):
    key = f"{repo_name}_{version}"
    if key in execution_logs_history:
        return {"logs": "".join(execution_logs_history[key])}
    return {"logs": ""}

@router.websocket("/ws/repository/{repo_name}/logs/{version}")
async def execution_logs_ws(websocket: WebSocket, repo_name: str, version: str):
    await websocket.accept()
    key = f"{repo_name}_{version}"
    
    # Send history first
    if key in execution_logs_history:
        for line in execution_logs_history[key]:
            await websocket.send_text(line)
            
    # Then stream live logs
    if key in execution_results and execution_results[key].get("buildStatus") == "Pending":
        queue = asyncio.Queue()
        if key not in execution_log_queues:
            execution_log_queues[key] = []
        execution_log_queues[key].append(queue)
        
        try:
            while True:
                line = await queue.get()
                if line is None:
                    break
                await websocket.send_text(line)
        except WebSocketDisconnect:
            pass
        finally:
            if queue in execution_log_queues.get(key, []):
                execution_log_queues[key].remove(queue)
    else:
        # Execution already finished
        pass
    
    try:
        await websocket.close()
    except Exception:
        pass

# Project Runner Module
from app.services.project_runner_service import project_runner_service

@router.post("/run/start", response_model=RunStatusResponse)
async def start_project(request: RunStartRequest, http_request: Request, session_id: str = Depends(get_session_id)):
    # Guard: Check if Repository Analysis is complete
    analysis_completed = False
    try:
        from app.services.remote_cache_service import remote_cache_service
        data = remote_cache_service.load_report(session_id, request.repoName, "last_analysis.json")
        if data and data.get("fullBrdReport"):
            analysis_completed = True
    except Exception:
        pass
        
    if not analysis_completed:
        return JSONResponse(status_code=403, content={"error": "Repository Analysis must be completed before running the project."})
    await project_runner_service.start_project(request.repoName, session_id=session_id)
    return attach_preview_url(project_runner_service.get_status(request.repoName), http_request, request.repoName)

@router.post("/run/stop", response_model=RunStatusResponse)
async def stop_project(request: RunStartRequest, http_request: Request):
    await project_runner_service.stop_project(request.repoName)
    return attach_preview_url(project_runner_service.get_status(request.repoName), http_request, request.repoName)

@router.get("/run/status/{repo_name}", response_model=RunStatusResponse)
async def get_project_status(repo_name: str, http_request: Request):
    return attach_preview_url(project_runner_service.get_status(repo_name), http_request, repo_name)

@router.post("/run/selenium/{repo_name}")
async def run_selenium_tests(repo_name: str):
    # Guard: Check if Project Runner is complete
    runner_completed = False
    try:
        status = project_runner_service.get_status(repo_name).get("status")
        if status in ["RUNNING", "RUNNING_API", "SUCCESS", "SUCCESSFUL"]:
            runner_completed = True
    except Exception:
        pass

    if not runner_completed:
        return JSONResponse(status_code=403, content={"error": "Project Runner must be completed before starting functional testing."})

    try:
        # Implementation logic here
        return {"status": "triggered"}
    except Exception as e:
        return JSONResponse(status_code=500, content={"message": str(e)})

@router.get("/run/logs/{repo_name}")
async def get_project_logs(repo_name: str):
    return {"logs": project_runner_service.get_logs(repo_name)}


async def _close_preview_stream(response: httpx.Response, client: httpx.AsyncClient):
    await response.aclose()
    await client.aclose()


async def _proxy_preview_request(repo_name: str, request: Request, path: str = ""):
    status = project_runner_service.get_status(repo_name)
    port = status.get("port")
    if not port:
        return JSONResponse(status_code=404, content={"error": "Preview server is not running"})

    target_base_url = f"http://127.0.0.1:{port}"
    proxy_prefix = f"{PREVIEW_PROXY_PREFIX}/{repo_name}"
    target_path = f"/{path.lstrip('/')}" if path else "/"

    forward_headers = {}
    for key, value in request.headers.items():
        if key.lower() not in {"host", "content-length"}:
            forward_headers[key] = value

    client = httpx.AsyncClient(base_url=target_base_url, follow_redirects=False, timeout=60.0)
    upstream_request = client.build_request(
        request.method,
        target_path,
        headers=forward_headers,
        content=request.stream(),
    )

    try:
        upstream_response = await client.send(upstream_request, stream=True)
    except httpx.RequestError:
        await client.aclose()
        return JSONResponse(status_code=502, content={"error": "Preview server is not reachable or timed out"})

    headers = dict(upstream_response.headers)
    headers.pop("x-frame-options", None)
    headers.pop("content-security-policy", None)
    headers.pop("transfer-encoding", None)
    headers.pop("content-encoding", None)

    location = upstream_response.headers.get("location")
    if location:
        resolved_location = urljoin(f"{target_base_url}/", location)
        parsed_location = urlsplit(resolved_location)
        if parsed_location.hostname in {"127.0.0.1", "localhost"} and parsed_location.port == port:
            rewritten_path = parsed_location.path or "/"
            if not rewritten_path.startswith("/"):
                rewritten_path = f"/{rewritten_path}"
            rewritten_location = f"{proxy_prefix}{rewritten_path}"
            if parsed_location.query:
                rewritten_location = f"{rewritten_location}?{parsed_location.query}"
            headers["location"] = rewritten_location

    content_type = upstream_response.headers.get("content-type", "").lower()
    if "text/html" in content_type:
        body = await upstream_response.aread()
        encoding = upstream_response.encoding or "utf-8"
        html = body.decode(encoding, errors="replace")
        html = rewrite_html_preview_assets(html, proxy_prefix)
        headers.pop("content-length", None)
        return Response(
            content=html,
            status_code=upstream_response.status_code,
            headers=headers,
            media_type=upstream_response.headers.get("content-type"),
        )

    return StreamingResponse(
        upstream_response.aiter_raw(),
        status_code=upstream_response.status_code,
        headers=headers,
        background=BackgroundTask(_close_preview_stream, upstream_response, client),
    )


@router.api_route("/run/preview/{repo_name}", methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD"])
async def preview_root(repo_name: str, request: Request):
    return await _proxy_preview_request(repo_name, request)


@router.api_route("/run/preview/{repo_name}/{path:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD"])
async def preview_path(repo_name: str, path: str, request: Request):
    return await _proxy_preview_request(repo_name, request, path)

# ── Playwright Testing Module ──────────────────────────────────────────
from app.services.playwright_service import playwright_service
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

@router.post("/run/playwright/{repo_name}")
async def run_playwright_tests(repo_name: str):
    # Guard: Check if Project Runner is complete
    runner_completed = False
    try:
        status = project_runner_service.get_status(repo_name).get("status")
        if status in ["RUNNING", "RUNNING_API", "SUCCESS", "SUCCESSFUL"]:
            runner_completed = True
    except Exception:
        pass

    if not runner_completed:
        return JSONResponse(status_code=403, content={"error": "Project Runner must be completed before starting functional testing."})

    try:
        # Implementation logic here
        return {"status": "triggered"}
    except Exception as e:
        return JSONResponse(status_code=500, content={"message": str(e)})

@router.get("/playwright/{repo_name}/status")
async def playwright_status(repo_name: str, session_id: str = Depends(get_session_id)):
    """Return Playwright detection status and cached test results for a migrated project."""
    with get_project_dir_context(session_id, repo_name) as project_dir:
        status = playwright_service.get_status(repo_name, project_dir)
        # Make htmlReportUrl absolute so frontend can open it directly
        if status.get("htmlReportUrl") and status["htmlReportUrl"].startswith("/api/"):
            pass  # already relative — frontend will prepend the API base URL
        return JSONResponse(content=status)


@router.post("/playwright/{repo_name}/run")
@router.post("/playwright/{repo_name}/run")
async def playwright_run(repo_name: str, background_tasks: BackgroundTasks, session_id: str = Depends(get_session_id)):
    """Kick off Playwright tests for the migrated project in the background."""
    with get_project_dir_context(session_id, repo_name) as project_dir:
        if not project_dir.exists():
            return JSONResponse(
                status_code=404,
                content={"error": f"Project '{repo_name}' not found in workspace."}
            )

        # Instead of failing fast, we check detection. If it's false, we know run_playwright_tests will auto-generate it.
        detection = playwright_service.detect_playwright(project_dir)

        # Mark as RUNNING immediately so UI can show spinner
        playwright_service._results[repo_name] = {**detection, "status": "RUNNING"}

        # Run tests in the background (non-blocking)
        async def _run():
            await playwright_service.run_playwright_tests(repo_name, project_dir)

        background_tasks.add_task(_run)
        return JSONResponse(content={**detection, "status": "RUNNING"})

@router.get("/playwright/{repo_name}/report/{file_path:path}")
@router.get("/playwright/{repo_name}/report/{file_path:path}")
async def playwright_report(repo_name: str, file_path: str, session_id: str = Depends(get_session_id)):
    """Serve the Playwright HTML report static files."""
    with get_project_dir_context(session_id, repo_name) as project_dir:
        report_dir = project_dir / "playwright-report"

        if not report_dir.exists():
            return JSONResponse(status_code=404, content={"error": "Playwright HTML report not found. Run tests first."})

        # Sanitize path to prevent directory traversal
        safe_path = Path(file_path).name if "/" not in file_path else file_path
        full_path = (report_dir / file_path).resolve()

        # Ensure resolved path is still inside report_dir
        try:
            full_path.relative_to(report_dir.resolve())
        except ValueError:
            return JSONResponse(status_code=403, content={"error": "Access denied."})

        if not full_path.exists():
            return JSONResponse(status_code=404, content={"error": f"File not found: {file_path}"})

        return FileResponse(str(full_path))


# ── New Playwright Endpoints matching exact user request ────────────────
# ── New Playwright Endpoints matching exact user request ────────────────
@router.get("/migration/{id}/playwright/status")
async def get_migration_playwright_status(id: str):
    # Map id to repo_name (which is consistent with how we execute)
    return await playwright_status(repo_name=id)

@router.post("/migration/{id}/playwright/run")
async def run_migration_playwright(id: str, background_tasks: BackgroundTasks):
    return await playwright_run(repo_name=id, background_tasks=background_tasks)

@router.get("/migration/{id}/playwright/results")
async def get_migration_playwright_results(id: str):
    # Can return the cached status which contains the results
    return await playwright_status(repo_name=id)

@router.get("/migration/{id}/playwright/report/download")
async def download_migration_playwright_report(id: str, session_id: str = Depends(get_session_id)):
    with get_project_dir_context(session_id, id) as project_dir:
        report_dir = project_dir / "playwright-report"
    
        if not report_dir.exists():
            return JSONResponse(status_code=404, content={"error": "Playwright HTML report not found. Run tests first."})
        
        import shutil
        zip_path = project_dir / f"{id}_playwright_report.zip"
        shutil.make_archive(str(zip_path).replace(".zip", ""), 'zip', str(report_dir))
    
        return FileResponse(path=zip_path, filename=f"{id}_playwright_report.zip", media_type="application/zip")

@router.get("/migration/{id}/playwright/testcases")
@router.get("/migration/{id}/playwright/testcases")
async def get_migration_playwright_testcases(id: str, session_id: str = Depends(get_session_id)):
    # Optional endpoint: extract testcases from results if needed, or just return status
    with get_project_dir_context(session_id, id) as project_dir:
        res = playwright_service.get_status(id, project_dir)
    return JSONResponse(content={"testcases": [], "total": res.get("totalTests", 0)})

# ── Selenium Testing Endpoints ──────────────────────────────────────────
from app.services.selenium_service import SeleniumService
selenium_service = SeleniumService()

@router.get("/migration/{id}/selenium/status")
async def get_migration_selenium_status(id: str, session_id: str = Depends(get_session_id)):
    with get_project_dir_context(session_id, id) as project_dir:
        status = selenium_service.get_status(id, project_dir)
        return JSONResponse(content=status)

@router.post("/migration/{id}/selenium/run")
@router.post("/migration/{id}/selenium/run")
async def run_migration_selenium(id: str, background_tasks: BackgroundTasks, session_id: str = Depends(get_session_id)):
    with get_project_dir_context(session_id, id) as project_dir:
        if not project_dir.exists():
            return JSONResponse(
                status_code=404,
                content={"error": f"Project '{id}' not found in workspace."}
            )

        detection = selenium_service.detect_selenium(project_dir)
        selenium_service._results[id] = {**detection, "status": "RUNNING"}

        async def _run():
            await selenium_service.run_selenium_tests(id, project_dir)

        background_tasks.add_task(_run)
        return JSONResponse(content={**detection, "status": "RUNNING"})

@router.get("/migration/{id}/selenium/report")
@router.get("/migration/{id}/selenium/report")
async def get_migration_selenium_report_index(id: str):
    from fastapi.responses import RedirectResponse
    return RedirectResponse(url=f"/api/migration/{id}/selenium/report/allure-report/index.html")

@router.get("/migration/{id}/selenium/report/download")
async def download_migration_selenium_report(id: str, session_id: str = Depends(get_session_id)):
    with get_project_dir_context(session_id, id) as project_dir:
        report_dir = project_dir / "selenium-report" / "allure-report"
    
        if not report_dir.exists():
            # Fallback if allure hasn't generated but maybe report.html exists
            report_dir = project_dir / "selenium-report"
            if not report_dir.exists():
                return JSONResponse(status_code=404, content={"error": "Selenium report not found. Run tests first."})
            
        import shutil
        zip_path = project_dir / f"{id}_selenium_report.zip"
        shutil.make_archive(str(zip_path).replace(".zip", ""), 'zip', str(report_dir))
    
        return FileResponse(path=zip_path, filename=f"{id}_selenium_report.zip", media_type="application/zip")

@router.get("/migration/{repo_name}/selenium/report/{file_path:path}")
@router.get("/migration/{repo_name}/selenium/report/{file_path:path}")
async def get_selenium_report_file(repo_name: str, file_path: str, session_id: str = Depends(get_session_id)):
    import mimetypes
    with get_project_dir_context(session_id, repo_name) as project_dir:
        report_dir = project_dir / "selenium-report"
    
        if not report_dir or not report_dir.exists():
            return HTMLResponse("<h1>Report not found. Please run the Selenium tests first.</h1>")
    
        if not file_path:
            file_path = "allure-report/index.html"
        
        full_path = report_dir / file_path
        if full_path.exists() and full_path.is_file():
            mt, _ = mimetypes.guess_type(str(full_path))
            if not mt:
                mt = "application/octet-stream"
            return FileResponse(full_path, media_type=mt)
        return HTMLResponse(f"<h1>File not found: {file_path}</h1>", status_code=404)


@router.websocket("/ws/run/logs/{repo_name}")
@router.websocket("/ws/run/logs/{repo_name}")
async def run_project_logs_ws(websocket: WebSocket, repo_name: str):
    await websocket.accept()
    
    # Send historical logs first
    logs = project_runner_service.get_logs(repo_name)
    if logs:
        await websocket.send_text(logs)
        
    # Register queue to stream live logs
    queue = asyncio.Queue()
    if repo_name not in project_runner_service.log_queues:
        project_runner_service.log_queues[repo_name] = []
    project_runner_service.log_queues[repo_name].append(queue)
    
    try:
        while True:
            line = await queue.get()
            if line is None:  # EOF signal
                break
            await websocket.send_text(line)
    except WebSocketDisconnect:
        pass
    finally:
        if repo_name in project_runner_service.log_queues and queue in project_runner_service.log_queues[repo_name]:
            project_runner_service.log_queues[repo_name].remove(queue)
        try:
            await websocket.close()
        except Exception:
            pass

from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
import mimetypes

@router.get("/migration/{repo_name}/playwright/report")
async def get_playwright_report_index(repo_name: str):
    return RedirectResponse(url=f"/api/migration/{repo_name}/playwright/report/index.html")

@router.get("/migration/{repo_name}/playwright/report/{file_path:path}")
async def get_playwright_report_file(repo_name: str, file_path: str, session_id: str = Depends(get_session_id)):
    from app.services.playwright_service import playwright_service
    from app.config import app_config
    with get_project_dir_context(session_id, repo_name) as project_dir:
    
        report_dir = playwright_service.get_report_dir(repo_name, project_dir)
        if not report_dir or not report_dir.exists():
            return HTMLResponse("<h1>Report not found. Please run the Playwright tests first.</h1>")
    
        if not file_path:
            file_path = "index.html"
        
        full_path = report_dir / file_path
        if full_path.exists() and full_path.is_file():
            mt, _ = mimetypes.guess_type(str(full_path))
            if not mt:
                mt = "application/octet-stream"
            return FileResponse(full_path, media_type=mt)
        return HTMLResponse(f"<h1>File not found: {file_path}</h1>", status_code=404)


@router.post("/system/run-ui-tests")
@router.post("/system/run-ui-tests")
async def run_ui_tests(background_tasks: BackgroundTasks):
    def _run_tests():
        import subprocess
        # Path to frontend root
        frontend_dir = app_config.project_root.parent / "frontend"
        if not frontend_dir.exists():
            frontend_dir = app_config.project_root / "frontend"
        if not frontend_dir.exists():
            frontend_dir = Path(r"c:\Users\ST-Sivaranjini\Downloads\java_convertion 4\frontend")
            
        subprocess.Popen(
            "npx playwright test --headed",
            cwd=str(frontend_dir),
            shell=True
        )
    
    background_tasks.add_task(_run_tests)
    return {"status": "started", "message": "UI tests triggered in headed mode."}



from app.services.ai_test_selector_service import ai_test_selector_service

@router.get('/functional-testing/{repositoryId}/recommendation')
async def get_test_recommendation(repositoryId: str):
    try:
        return ai_test_selector_service.recommend_tools(repositoryId)
    except Exception as e:
        return JSONResponse(status_code=400, content={'error': str(e)})

@router.get('/functional-testing/{repositoryId}/ui/files')
async def get_ui_test_files(repositoryId: str):
    try:
        return ai_test_selector_service.get_ui_files(repositoryId)
    except Exception as e:
        return JSONResponse(status_code=400, content={'error': str(e)})

@router.get('/functional-testing/{repositoryId}/api/files')
async def get_api_test_files(repositoryId: str):
    try:
        return ai_test_selector_service.get_api_files(repositoryId)
    except Exception as e:
        return JSONResponse(status_code=400, content={'error': str(e)})

@router.get('/functional-testing/{repositoryId}/files/{fileId:path}/download')
async def download_test_file(repositoryId: str, fileId: str):
    # Mock download file
    content = f"// Test file content for {fileId}\\n\\ndescribe('Test', () => {{\\n  it('works', () => {{\\n    expect(true).toBe(true);\\n  }});\\n}});"
    return Response(content=content, media_type='text/plain', headers={'Content-Disposition': f'attachment; filename={fileId.split("/")[-1] if "/" in fileId else fileId}.js'})

@router.get('/functional-testing/{repositoryId}/ui/download-all')
async def download_all_ui_files(repositoryId: str):
    import io, zipfile
    zip_buffer = io.BytesIO()
    with zipfile.ZipFile(zip_buffer, 'a', zipfile.ZIP_DEFLATED, False) as zip_file:
        zip_file.writestr('ui_tests/LoginTest.spec.js', '// Mock login test')
        zip_file.writestr('ui_tests/NavigationTest.spec.js', '// Mock nav test')
    return Response(content=zip_buffer.getvalue(), media_type='application/zip', headers={'Content-Disposition': 'attachment; filename=ui_tests.zip'})

@router.get('/functional-testing/{repositoryId}/api/download-all')
async def download_all_api_files(repositoryId: str):
    import io, zipfile
    zip_buffer = io.BytesIO()
    with zipfile.ZipFile(zip_buffer, 'a', zipfile.ZIP_DEFLATED, False) as zip_file:
        zip_file.writestr('api_tests/UserControllerTest.java', '// Mock user test')
    return Response(content=zip_buffer.getvalue(), media_type='application/zip', headers={'Content-Disposition': 'attachment; filename=api_tests.zip'})

@router.get('/functional-testing/{repositoryId}/reports/ui/download')
async def download_ui_report(repositoryId: str):
    return Response(content='<html><body><h1>UI Report</h1></body></html>', media_type='text/html', headers={'Content-Disposition': 'attachment; filename=ui_report.html'})

@router.get('/functional-testing/{repositoryId}/reports/api/download')
async def download_api_report(repositoryId: str):
    return Response(content='<html><body><h1>API Report</h1></body></html>', media_type='text/html', headers={'Content-Disposition': 'attachment; filename=api_report.html'})
