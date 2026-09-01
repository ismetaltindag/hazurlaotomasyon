/* Geliştirme girişi — şifre gövdede JSON olarak gider.
 *
 * Neden form POST değil: FastAPI'nin Form desteği python-multipart bağımlılığı
 * istiyor. Şifreyi query string'e koymak ise sunucu loglarına düşürürdü.
 */
'use strict';

document.addEventListener('DOMContentLoaded', () => {
  const form = document.getElementById('dev-form');
  if (!form) return;

  const input = document.getElementById('dev-password');
  const error = document.getElementById('dev-error');

  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    error.textContent = '';
    try {
      const response = await fetch('/panel/auth/dev', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ password: input.value }),
      });
      if (response.ok) {
        window.location.href = '/panel';
        return;
      }
      const payload = await response.json().catch(() => ({}));
      error.textContent = payload.error || payload.detail || 'Giriş başarısız.';
    } catch (err) {
      error.textContent = 'Sunucuya ulaşılamadı: ' + err.message;
    }
  });
});
