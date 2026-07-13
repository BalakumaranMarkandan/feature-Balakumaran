import os
from pathlib import Path
from typing import List, Dict, Any
from app.services.github_api_client import GitHubApiClient

class RepositoryAdapter:
    # Excluded directory names (anywhere in the path segment)
    EXCLUDED_DIRS = {
        ".git", ".github", "node_modules", "dist", "build", "coverage",
        ".cache", ".next", ".nuxt", ".idea", ".vscode", "target", "vendor", "bin"
    }

    # Excluded binary file extensions
    EXCLUDED_EXTENSIONS = {
        ".png", ".jpg", ".jpeg", ".gif", ".svg", ".ico", ".zip", ".rar",
        ".jar", ".war", ".exe", ".dll", ".pdf", ".mp4"
    }

    # Required filenames
    REQUIRED_FILENAMES = {
        "package.json", "package-lock.json", "pnpm-lock.yaml", "yarn.lock",
        "pom.xml", "build.gradle", "settings.gradle",
        "requirements.txt",
        "Cargo.toml",
        "composer.json",
        "playwright.config.js", "playwright.config.ts",
        "jest.config.js",
        "webpack.config.js",
        "vite.config.ts",
        "tsconfig.json"
    }

    # Required folder names
    REQUIRED_FOLDER_NAMES = {
        "src", "tests", "test", "pages", "components",
        "controllers", "services", "routes", "utils"
    }

    def should_download_file(self, path_str: str) -> bool:
        # Check if the path points to a file in an excluded directory
        parts = path_str.split("/")
        for part in parts[:-1]:  # check all parent directories
            if part in self.EXCLUDED_DIRS:
                return False

        # Check binary file extension exclusion
        filename = parts[-1]
        _, ext = os.path.splitext(filename.lower())
        if ext in self.EXCLUDED_EXTENSIONS:
            return False

        # Rule 1: Match exact required filenames
        if filename in self.REQUIRED_FILENAMES:
            return True

        # Rule 2: Match if any parent folder segment matches the required folder names
        for part in parts[:-1]:
            if part in self.REQUIRED_FOLDER_NAMES:
                return True

        return False

    def fetch_and_adapt(self, repo_url: str, target_dir: Path, github_token: str = None) -> List[str]:
        # 1. Initialize Client
        token_to_use = github_token.strip() if github_token else os.getenv("GITHUB_TOKEN", "")
        client = GitHubApiClient(token_to_use)

        # 2. Get default branch & tree
        owner, repo = client.extract_owner_repo(repo_url)
        repo_info = client.get_repository_info(owner, repo)
        default_branch = repo_info.get("default_branch", "main")
        tree = client.get_repository_tree(owner, repo, default_branch)

        # 3. Filter tree
        files_to_download = []
        for item in tree:
            if item.get("type") == "blob":
                path_str = item.get("path", "")
                if self.should_download_file(path_str):
                    files_to_download.append(path_str)

        # 4. Download concurrently
        client.download_files_in_batches(owner, repo, files_to_download, target_dir)
        return files_to_download

repository_adapter = RepositoryAdapter()
