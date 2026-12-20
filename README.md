# CRAFT Archive

CRAFT Archive is an optional module for reviewing incoming documents. This local Python pilot lets you put pages in order, keep two letters in the same scan separate and copy an explicitly assigned file to a new destination. The source stays in place.

## Try the pilot

Use Python 3.10 or later on Windows or Linux with a private temporary directory on a local filesystem that supports hard links. From the repository root, enter the source directory and run the [synthetic example](docs/PILOT.md).

```sh
cd src
python -B -m craft_archive.demo
```

Use `python3` if that is the Python command on your system. The example creates temporary fictional inputs, prints a JSON report and cleans up its own files. It needs no database, scanner, network service or Knowledgebase installation.

## What the pilot checks

- **Which pages belong together?** Review scan order and correct a logical split. A revised assignment invalidates earlier views. Permission to see one letter does not grant permission to copy the entire file.
- **Is the input complete?** A trusted caller supplies the expected revision, the assignment and current access decisions. A partial input, a conflicting destination or a revoked grant stops the operation.
- **Did the copy finish?** The transfer checks file identity and content. After an interruption, reconcile the local journal and the destination before retrying. Never infer success from a matching filename.

Use only synthetic data. This pilot works with supplied page metadata. Physical scanning, OCR, password-protected storage and automatic removal of source files are outside its scope.

## Help shape the module

Describe a fictional filing decision with the expected destination and one case where the operation must stop. Do not post personal scans, actual folder names or file listings.

[Contribute](CONTRIBUTING.md) · [Report a security concern](SECURITY.md) · [Apache 2.0 license](LICENSE)
