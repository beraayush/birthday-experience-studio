# Birthday Experience Studio

Built with **GitHub + Vercel + Cloudinary** only (no external database).
- Frontend + Flask API: `index.html` and `app.py`
- Media & JSON storage: Cloudinary (`wishprise/projects/<id>.json`, `wishprise/reactions/<id>.json`, and signed media uploads)

## Quick Deploy
1. Push this folder to a new GitHub repository.
2. Import into Vercel and add `CLOUDINARY_CLOUD_NAME`, `CLOUDINARY_API_KEY`, and `CLOUDINARY_API_SECRET` under **Settings -> Environment Variables**.
3. Open `/api/health?store=1` after deployment to verify Cloudinary read/write checks.
"# birthday-experience-studio" 
