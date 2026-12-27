# Daftar Fitur

## Dashboard

Halaman utama menampilkan ringkasan bulan berjalan:

- **Total kendaraan** — seluruh unit terdaftar
- **Tersedia** — unit dengan status AVAILABLE
- **Disewa** — unit sedang dirental (status RENTED)
- **Pemasukan bulan ini** — total pembayaran di bulan terpilih
- **Pengeluaran bulan ini** — total maintenance + biaya lain
- Period picker untuk mengganti bulan
- Grup menu akses cepat ke semua modul

## Tema Tampilan

- Pilihan tema tersedia di menu gear pengguna.
- Mode: Terang, Gelap, Ikuti Sistem.
- Aksen: Indigo (default, nilai `purple`), Pink (nilai `orange`), atau Grayscale (seluruh warna aksen, tautan, tombol, dan status menjadi abu-abu netral).
- Preferensi disimpan per user di database dan diterapkan lintas perangkat.
- Hover, selected, focus ring, dan shadow memakai token tema yang sama.
- Logo Zandev tetap; seluruh ikon modul di sidebar dan dashboard mengikuti aksen aktif (Indigo/Pink).
- Tombol solid memakai teks putih; aksi tambah/sukses memakai hijau yang lebih cerah.
- Card statistik dan card admin memakai background putih pada light mode.

## Manajemen Kendaraan

- CRUD kendaraan: nomor polisi, merek, model, tahun, warna, transmisi, bahan bakar, jumlah kursi, tarif harian, uang jaminan, odometer, status
- Filter berdasarkan status, kategori, transmisi, bahan bakar
- Pencarian berdasarkan nomor polisi, merek, model
- **Upload foto kendaraan** via Supabase Storage (maks 5 foto @1MB). UI inline dengan tombol upload, preview thumbnail, dan hapus

## Manajemen Pelanggan

- CRUD pelanggan: nama, nomor identitas, telepon, email, alamat
- Pencarian dan export CSV

## Order Rental

- **Invoice otomatis** format: `order-rental-{tahun}-{nomor_urut}` (contoh: order-rental-2026-001)
- Input: pelanggan, kendaraan, tanggal mulai, tanggal kembali, odometer awal
- Finansial: tarif harian, diskon, biaya tambahan, uraian biaya tambahan (textarea), uang jaminan
- **Format uang Indonesia** — input memakai titik ribuan dan koma desimal (`1.500.000`, `1.500.000,50`); nilai bulat tidak menampilkan `,00`
- **Kalkulasi real-time** — subtotal dan total terupdate otomatis saat input diubah (client-side JS)
- **Status workflow:** DRAFT → AKTIF (tombol "Aktifkan") → SELESAI (tombol "Selesaikan"); ACTIVE dapat dibatalkan (tombol "Batalkan")
- DRAFT tidak memblokir slot booking dan tidak menandai kalender sibuk
- Validasi tumpang tindih tanggal rental
- Delete hanya diizinkan untuk DRAFT; ACTIVE/COMPLETED dibatalkan lewat CANCELLED
- Inline pembayaran multi-metode
- **Biaya tambahan otomatis** — field `additional_fee` + `additional_fee_description` otomatis membuat record `OtherExpense` (jenis "Biaya Operasional Perjalanan") dengan status: Direncanakan → Dikerjakan → Selesai, mengikuti status order rental; `payee` otomatis terisi nama pelanggan
- **Sinkronisasi status kendaraan** — saat order diaktifkan, status kendaraan otomatis berubah dari Tersedia → Disewa; saat order diselesaikan/dibatalkan, status kendaraan otomatis kembali ke Tersedia
- Unit berstatus Perawatan/Tidak aktif tidak bisa diaktifkan; order yang selesai lebih awal (waktu kembali diisi) membebaskan jadwal
- Waktu kembali tidak boleh sebelum mulai sewa; diskon tidak boleh melebihi subtotal ditambah biaya tambahan
- Menghapus order draf ikut menghapus biaya otomatisnya yang masih direncanakan

## Pembayaran

- Metode: Tunai, Transfer Bank, Kartu Debit, Kartu Kredit, QRIS
- Per transaksi bisa banyak pembayaran (angsuran)
- **Invoice otomatis** format: `pay-{tahun}-{5 digit urutan}` (contoh: pay-2026-00001)
- Nomor referensi dan catatan opsional

## Kalender Booking

- Tampilan kalender interaktif untuk semua rental dan maintenance
- Filter per kendaraan dan status rental
- Klik tanggal untuk tambah rental baru (diarahkan ke form dengan tanggal terisi)
- **Drag & drop** untuk mengubah jadwal rental
- Color legend: rental aktif, draf (abu-abu, tidak memblokir), maintenance, ketersediaan
- Order yang sudah selesai tidak dapat digeser; menggeser order lain ikut menggeser waktu kembali bila sudah diisi

## Maintenance Kendaraan

- Pencatatan maintenance: kendaraan, kategori, bengkel, tanggal, odometer
- Kategori: ganti oli, sparepart mesin, kaki-kaki, service accu, lainnya
- Biaya total per maintenance
- Status workflow: Rencana → Dalam Pengerjaan → Selesai → Dibatalkan
- Riwayat lengkap dengan kolom pencarian

## Manajemen Bengkel

- Daftar bengkel/vendor: nama, kontak person, telepon, alamat

## Biaya Operasional Lain

- Jenis biaya: pajak kendaraan, alat kantor, biaya tak terduga, dll
- Pencatatan: tanggal, penerima, deskripsi, total biaya, nomor referensi
- Status workflow seperti maintenance
- **Invoice otomatis** format: `expense-{tahun}-{5 digit urutan}` (contoh: expense-2026-00001)

## Laporan Keuangan

- Ringkasan periode: total pemasukan, total pengeluaran, laba/rugi
- Rincian transaksi: pembayaran, biaya lain, maintenance
- Tabel interaktif: sorting, pencarian
- **Export CSV** untuk pemrosesan eksternal
- Akses halaman ini butuh izin lihat pembayaran, biaya lain, dan maintenance; kalender butuh izin lihat order (ubah jadwal: izin ubah order); foto kendaraan butuh izin ubah kendaraan

## Navigasi Sidebar

- 3 accordion utama: **Master Data**, **Transaksi**, **Keuangan** — satu level accordion untuk setiap kategori
- Setiap item menu berupa link langsung ke halaman daftar (list page)
- **Tombol "+" (add)** muncul saat hover di samping kanan item — klik untuk langsung ke halaman tambah (create)
- Tombol "+" tidak tampil untuk menu yang tidak memiliki halaman tambah (contoh: Kalender Booking, Laporan Keuangan)
- **Active state** (highlight) pada menu yang sedang dibuka
- **Search filter** (`Ctrl+K`) — mencari menu di sidebar secara real-time
- Preferensi collapsed/expanded tersimpan di `localStorage` dan diingat antar sesi
- Tombol ikon pencarian (search) tampil saat sidebar collapsed; klik untuk expand dan langsung fokus ke input pencarian
- Saat sidebar expanded, ikon pencarian di tombol tersembunyi
- **Menu Dashboard** — item paling atas di sidebar, mengarah ke `/admin/`

## Keamanan

- **Rate limiting login admin** — maks 5 percobaan gagal per 15 menit, block 30 menit
- **Auto logout idle** — user otomatis logout setelah tidak ada aktivitas server (lama dikonfigurasi via `DJANGO_SESSION_TIMEOUT`, default 1 jam)
- HTTPS enforced + HSTS 1 tahun + preload
- Secure cookies (session + CSRF)
- ALLOWED_HOSTS dibatasi otomatis via Render
- Credential via environment variables (tidak hardcoded)

## Perbaikan UI/UX

- Total order dibulatkan ke rupiah penuh; sisa pembayaran tidak pernah negatif, kelebihan bayar tampil di field terpisah.
- Format uang tanpa `,00` bila bulat; kartu pendapatan/pengeluaran menampilkan nominal penuh saat kursor diarahkan.
- Dashboard: panel "Perlu perhatian" (terlambat kembali, belum lunas, kendaraan perawatan), kartu kendaraan bisa diklik ke daftar terfilter, dan "Tindakan terbaru" menampilkan jenis aksi tanpa entri duplikat.
- Form: tanggal dan waktu sebaris, tanda `*` pada field wajib, ikon hapus di samping dropdown disembunyikan.
- Daftar order: badge status berlatar, tabel lebar bisa digulir horizontal.
- Radius kartu hanya dua ukuran (`--rental-radius-sm` 0,5rem dan `--rental-radius-lg` 0,75rem); shadow kartu dihilangkan, hanya popup yang memakai shadow tipis.
- Aksesibilitas: outline fokus keyboard dan dukungan `prefers-reduced-motion`.

## Dashboard

- Tombol aksi cepat: Order rental, Pembayaran, Maintenance.
- Kartu uang: Pendapatan dan Pengeluaran (dibanding bulan sebelumnya), Laba bersih, dan Belum dibayar (order aktif dan order selesai yang belum lunas).
- Grafik 6 bulan pendapatan vs pengeluaran, dengan tampilan tabel.
- Armada: utilisasi = hari tersewa / (jumlah kendaraan x hari dalam bulan); draf dan order dibatalkan tidak dihitung.
- Agenda 7 hari ke depan: pengambilan, pengembalian, draf, dan perawatan.
- Perlu perhatian dengan aksi langsung, dan aktivitas terbaru yang bisa dilipat. Navigasi memakai sidebar yang sama dengan halaman lain.

## Halaman Tambah dan Edit

- Semua form modul rental memakai tata letak dua kolom: kartu isian di kiri, aksi (dan ringkasan/harga) di kanan.
- Judul "Tambah ...", subjudul, contoh isian, tanda `*` untuk field wajib, dan tautan Batal.
- Di HP (lebar di bawah 576px) halaman tambah menampilkan tombol simpan utama dan Batal yang menempel di bawah layar.
- Kendaraan baru: foto diunggah setelah disimpan lewat tombol "Simpan & unggah foto".

## Halaman Masuk dan Keluar

- Kartu di tengah layar dengan ikon pada field dan tombol tampilkan sandi.
- Halaman keluar berisi konfirmasi dan tombol "Masuk kembali".
- Tema terakhir di perangkat tetap dipakai pada kedua halaman.
- Auto logout idle mengirim form logout (POST); aktivitas di tab lain menunda logout.
