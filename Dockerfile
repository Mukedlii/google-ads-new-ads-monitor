# Apify Python Actor — based on the official apify/actor-python template.
FROM apify/actor-python:3.13

# Tesseract OCR for recovering text from image creatives.
USER root
RUN apt-get update \
    && apt-get install -y --no-install-recommends tesseract-ocr \
    && rm -rf /var/lib/apt/lists/*

# Install dependencies.
COPY requirements.txt ./requirements.txt
RUN echo "PIP version: $(pip --version)" \
    && pip install --no-cache-dir -r requirements.txt

# Copy the Actor source code.
COPY . ./

# Run the Actor.
CMD ["python", "-m", "src"]
