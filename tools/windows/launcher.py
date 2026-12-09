from multiprocessing import freeze_support

if __name__ == "__main__":
    freeze_support()
    from album_copier.ui import main
    main()
