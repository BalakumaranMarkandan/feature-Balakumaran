import httpx
from typing import Dict, Any, List
import os
import time
import base64
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed

class GitHubApiClient:
    def __init__(self, token: str):
        self.token = token
        self.base_url = "https://api.github.com"
        self.headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28"
        }
        if self.token:
            self.headers["Authorization"] = f"Bearer {self.token}"

    def extract_owner_repo(self, url: str) -> tuple:
        parts = url.rstrip("/").split("/")
        if len(parts) >= 2:
            owner = parts[-2]
            repo = parts[-1]
            if repo.endswith(".git"):
                repo = repo[:-4]
            return owner, repo
        raise ValueError("Invalid GitHub URL format.")

    def handle_http_error(self, e: httpx.HTTPStatusError):
        status = e.response.status_code
        if status == 401:
            raise PermissionError("Invalid or expired GitHub Personal Access Token (PAT).")
        elif status == 403:
            rate_limit_remaining = e.response.headers.get("X-RateLimit-Remaining")
            if rate_limit_remaining == "0":
                raise PermissionError("GitHub API rate limit exceeded. Please try again later or configure a valid PAT.")
            raise PermissionError("Forbidden: Access to this repository is denied.")
        elif status == 404:
            raise FileNotFoundError("GitHub repository not found or is private (requires a valid GITHUB_TOKEN/PAT in settings/.env).")
        else:
            raise e

    def get_repository_info(self, owner: str, repo: str) -> Dict[str, Any]:
        try:
            with httpx.Client() as client:
                response = client.get(
                    f"{self.base_url}/repos/{owner}/{repo}",
                    headers=self.headers,
                    timeout=15.0
                )
                response.raise_for_status()
                return response.json()
        except httpx.HTTPStatusError as e:
            self.handle_http_error(e)
        except httpx.RequestError as e:
            raise ConnectionError(f"Network failure while communicating with GitHub API: {e}")

    def get_repository_tree(self, owner: str, repo: str, branch: str) -> List[Dict[str, Any]]:
        try:
            with httpx.Client() as client:
                response = client.get(
                    f"{self.base_url}/repos/{owner}/{repo}/git/trees/{branch}?recursive=1",
                    headers=self.headers,
                    timeout=20.0
                )
                response.raise_for_status()
                tree = response.json().get("tree", [])
                if not tree:
                    raise ValueError("The repository is empty.")
                return tree
        except httpx.HTTPStatusError as e:
            self.handle_http_error(e)
        except httpx.RequestError as e:
            raise ConnectionError(f"Network failure while communicating with GitHub API: {e}")

    def fetch_content(self, client: httpx.Client, owner: str, repo: str, path: str) -> bytes:
        retries = 3
        delay = 1.0
        for attempt in range(retries):
            try:
                response = client.get(
                    f"{self.base_url}/repos/{owner}/{repo}/contents/{path}",
                    headers=self.headers,
                    timeout=15.0
                )
                if response.status_code == 200:
                    data = response.json()
                    if isinstance(data, list):
                        raise ValueError(f"Path {path} is a directory, not a file.")
                    content_str = data.get("content", "")
                    content_str = "".join(content_str.split())
                    return base64.b64decode(content_str)
                elif response.status_code >= 500:
                    time.sleep(delay)
                    delay *= 2
                    continue
                else:
                    response.raise_for_status()
            except httpx.HTTPStatusError as e:
                # Do not retry on client errors (4xx) except potential rate limit triggers
                if attempt == retries - 1 or e.response.status_code in [401, 404]:
                    self.handle_http_error(e)
                time.sleep(delay)
                delay *= 2
            except (httpx.RequestError, Exception) as e:
                if attempt == retries - 1:
                    raise ConnectionError(f"Network failure downloading file {path}: {e}")
                time.sleep(delay)
                delay *= 2
        raise httpx.HTTPError("Max retries exceeded")

    def download_files_in_batches(self, owner: str, repo: str, paths: List[str], target_dir: Path, max_workers: int = 10):
        errors = []
        def download_single(path_str: str):
            with httpx.Client() as client:
                try:
                    content = self.fetch_content(client, owner, repo, path_str)
                    file_path = target_dir / path_str
                    file_path.parent.mkdir(parents=True, exist_ok=True)
                    file_path.write_bytes(content)
                except Exception as e:
                    errors.append(f"Failed to download {path_str}: {e}")

        # Parallel downloads using thread pool execution
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = [executor.submit(download_single, path) for path in paths]
            for future in as_completed(futures):
                future.result()
        if errors:
            raise RuntimeError("\n".join(errors))

github_api_client = GitHubApiClient(os.getenv("GITHUB_TOKEN", ""))
