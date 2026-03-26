import os
import yaml

def generate_github_actions_workflow():
    workflow = {
        "name": "LLM Evaluation Integration",
        "on": {
            "push": {"branches": ["main", "develop"]},
            "pull_request": {"branches": ["main"]}
        },
        "jobs": {
            "evaluate-prompts": {
                "runs-on": "ubuntu-latest",
                "steps": [
                    {"uses": "actions/checkout@v3"},
                    {
                        "name": "Set up Python",
                        "uses": "actions/setup-python@v4",
                        "with": {"python-version": "3.10"}
                    },
                    {
                        "name": "Install dependencies",
                        "run": "pip install -r requirements.txt pytest testcontainers"
                    },
                    {
                        "name": "Run LLM-as-a-Judge Evals",
                        "env": {
                            "OPENROUTER_API_KEY": "${{ secrets.OPENROUTER_API_KEY }}"
                        },
                        "run": "pytest tests/evals/ --llm-judge"
                    }
                ]
            }
        }
    }
    
    os.makedirs(".github/workflows", exist_ok=True)
    with open(".github/workflows/llm_eval.yml", "w") as f:
        yaml.dump(workflow, f, default_flow_style=False, sort_keys=False)

if __name__ == "__main__":
    generate_github_actions_workflow()
