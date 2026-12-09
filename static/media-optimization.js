(() => {
  const dataSaver = document.body.dataset.dataSaver === 'true';
  const autoplayPreference = document.body.dataset.autoplayVideos !== 'false';
  const videos = [...document.querySelectorAll('video[data-lazy-video]')];
  if (!videos.length) return;

  const prepareVideo = (video) => {
    const source = video.querySelector('source[data-src]');
    if (!source || source.getAttribute('src')) return;
    source.src = source.dataset.src;
    source.removeAttribute('data-src');
    video.load();
  };

  videos.forEach((video) => {
    const autoplay = video.dataset.autoplay === 'true' && autoplayPreference && !dataSaver;
    const toggle = video.parentElement.querySelector('[data-video-toggle]');
    video.preload = 'none';
    if (toggle) toggle.hidden = autoplay;

    if (toggle) {
      toggle.addEventListener('click', () => {
        prepareVideo(video);
        if (video.paused) video.play().catch(() => {});
        else video.pause();
      });
      video.addEventListener('play', () => {
        toggle.setAttribute('aria-label', 'Pause video');
        toggle.innerHTML = '<i class="fa-icon fa-solid fa-pause" aria-hidden="true"></i>';
      });
      video.addEventListener('pause', () => {
        toggle.setAttribute('aria-label', 'Play video');
        toggle.innerHTML = '<i class="fa-icon fa-solid fa-play" aria-hidden="true"></i>';
      });
    }

    video.dataset.tryAutoplay = autoplay ? 'true' : 'false';

    video.dataset.autoplay = String(autoplay);
  });

  if ('IntersectionObserver' in window) {
    const observer = new IntersectionObserver((entries) => {
      entries.forEach(({ target: video, isIntersecting }) => {
        if (!isIntersecting) {
          video.pause();
          return;
        }
        prepareVideo(video);
        if (video.dataset.tryAutoplay === 'true') {
          video.play().catch(() => {
            const playButton = video.parentElement.querySelector('[data-video-toggle]');
            if (playButton) playButton.hidden = false;
          });
        }
      });
    }, { rootMargin: '160px 0px', threshold: 0.05 });
    videos.forEach((video) => observer.observe(video));
  } else {
    videos.forEach((video) => {
      prepareVideo(video);
      if (video.dataset.tryAutoplay === 'true') {
        video.play().catch(() => { video.parentElement.querySelector('[data-video-toggle]')?.removeAttribute('hidden'); });
      }
    });
  }
})();
