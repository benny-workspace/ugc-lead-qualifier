FROM apify/actor-python:3.12

COPY requirements.txt ./

# Optional build-time trust bundle for managed networks. Never copied to the image.
RUN --mount=type=secret,id=build_ca,mode=0444 \
    if [ -f /run/secrets/build_ca ]; then export PIP_CERT=/run/secrets/build_ca; fi \
    && python -m pip install --no-cache-dir -r requirements.txt

COPY . ./

RUN python3 -m compileall -q src/

CMD ["python3", "-m", "src"]
