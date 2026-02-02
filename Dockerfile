FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY *.py .
COPY config.example.json .
COPY patterns/ patterns/

CMD ["python", "-c", "print('Twitter Nuclear Waste Removal Pipeline\\n\\nAvailable commands:\\n  python fetch_tweets.py        - Fetch tweets from Twitter API\\n  python parse_archive.py       - Parse a Twitter archive\\n  python prefilter.py           - Fast regex pre-filter (multilingual)\\n  python analyze.py             - Analyze tweets with Ollama LLM\\n  python review.py              - Interactive manual review\\n  python review_claude.py       - Automated review with Claude\\n  python delete_tweets.py       - Delete flagged tweets\\n  python index_to_opensearch.py - Index tweets to OpenSearch\\n\\nMount your config.json and run any command with:\\n  docker compose run pipeline python <script>.py')"]
