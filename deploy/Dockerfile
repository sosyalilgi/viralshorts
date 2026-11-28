# viralshorts — Docker / Dokploy image (Ubuntu 22.04 base)
# Hem Windows hem Docker'da aynı kodu çalıştırır.
FROM ubuntu:22.04

ENV DEBIAN_FRONTEND=noninteractive
ENV PYTHONUNBUFFERED=1
ENV PYTHONDONTWRITEBYTECODE=1

# Sistem bağımlılıkları: Python, ffmpeg, Firefox kütüphaneleri, wget/curl
# NOT: Ubuntu 22.04'te `firefox` paketi snap'tır ve Docker'da calismaz.
# Gercek Firefox asagida resmi tarball ile kurulur.
RUN apt-get update -qq && apt-get install -y -qq --no-install-recommends \
    python3 python3-pip python3-venv \
    ffmpeg \
    libgtk-3-0 libdbus-glib-1-2 libasound2 libx11-xcb1 libxcb-dri3-0 \
    libdrm2 libgbm1 libgl1 libglx-mesa0 libxcomposite1 libxdamage1 \
    libxfixes3 libxrandr2 libxrender1 libxtst6 libatk1.0-0 libatk-bridge2.0-0 \
    libcups2 libpango-1.0-0 libcairo2 libatspi2.0-0 libxshmfence1 \
    libjpeg8 libavcodec58 libavformat58 \
    wget curl ca-certificates bzip2 xz-utils tzdata \
    && rm -rf /var/lib/apt/lists/*

# Gercek Firefox (resmi Mozilla tarball — snap degil)
# NOT: wget -q yonlendirmeyi takip etmiyor/HTML indiriyor; curl -L kullan.
RUN curl -L -o /tmp/firefox.tar.xz \
        "https://download.mozilla.org/?product=firefox-latest&os=linux64&lang=en-US" \
    && tar -xf /tmp/firefox.tar.xz -C /opt \
    && ln -sf /opt/firefox/firefox /usr/local/bin/firefox \
    && rm /tmp/firefox.tar.xz \
    && /opt/firefox/firefox --version

# geckodriver (resmi GitHub release)
ARG GECKODRIVER_VERSION=v0.35.0
RUN wget -q "https://github.com/mozilla/geckodriver/releases/download/${GECKODRIVER_VERSION}/geckodriver-${GECKODRIVER_VERSION}-linux64.tar.gz" \
    -O /tmp/geckodriver.tar.gz \
    && tar -xzf /tmp/geckodriver.tar.gz -C /usr/local/bin \
    && rm /tmp/geckodriver.tar.gz \
    && chmod +x /usr/local/bin/geckodriver

WORKDIR /app

# Python bağımlılıkları (sistem python3 içine, venv'e gerek yok)
COPY requirements.txt /app/requirements.txt
RUN pip3 install --no-cache-dir -r /app/requirements.txt

# Proje kodu
COPY . /app

# Klasik yollar
RUN mkdir -p /app/.mp /app/.mp/thumbnails /app/.mp/upload_debug \
             /app/assets/final /app/intelligence /app/storage/firefox_profile

EXPOSE 8000

CMD ["bash", "-c", "\
  python3 -m modules.bootstrap --all && \
  (python3 scheduler.py --loop &) && \
  python3 webapp.py --host 0.0.0.0 --port 8000 \
"]
