FROM python@sha256:b18b261e1b4974b4f321451ad5251ded85abb22c2b8b262da527dda1d031ab30 AS deps
COPY wheels /wheels
RUN python -m pip install --no-cache-dir --no-index --find-links=/wheels --prefix=/install pillow numpy pandas matplotlib pytest beautifulsoup4 lxml requests sympy scipy networkx graphviz wordcloud opencv-python-headless imageio imageio-ffmpeg seaborn openpyxl qrcode jieba
COPY fonts /fonts
COPY extract_fonts.py /extract_fonts.py
RUN PYTHONPATH=/install/lib/python3.12/site-packages python /extract_fonts.py /fonts /fonts-out
FROM python@sha256:b18b261e1b4974b4f321451ad5251ded85abb22c2b8b262da527dda1d031ab30
COPY debs /debs
RUN dpkg -i /debs/*.deb && rm -rf /debs
COPY --from=deps /install/ /usr/local/
COPY --from=deps /fonts-out/ /usr/local/share/fonts/noto/
COPY runner.py exporter.py matplotlibrc /opt/
RUN fc-cache -f && chmod 0555 /opt/runner.py /opt/exporter.py && chmod 0444 /opt/matplotlibrc
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MATPLOTLIBRC=/opt/matplotlibrc
USER 65534:65534
WORKDIR /work
CMD ["sleep", "80"]
